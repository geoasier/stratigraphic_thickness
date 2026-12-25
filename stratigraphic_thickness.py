# -*- coding: utf-8 -*-
"""
Stratigraphic Thickness Calculator
-----------------------------------
Estima el espesor estratigrafico de uno o varios tramos seleccionados sobre
el mapa, mediante el clasico calculo trigonometrico usado en campo
(distancia horizontal + buzamiento, corregido con el desnivel del DEM).

Metodo valido para series continuas sin deformacion tectonica: se empieza
por la base de la serie y cada clic nuevo cierra un segmento y abre el
siguiente, permitiendo encadenar varios tramos (por ejemplo, separados por
zonas cubiertas), cada uno con su propio buzamiento.
"""

from qgis.PyQt.QtWidgets import (
    QDialog, QVBoxLayout, QLabel,
    QMessageBox, QAction, QComboBox, QListWidget, QListWidgetItem,
    QShortcut, QInputDialog, QCheckBox, QWidget, QHBoxLayout, QPushButton, QStackedWidget
)
from qgis.PyQt.QtCore import Qt, QSettings, QUrl, QRectF, QPointF, QTimer
from qgis.PyQt.QtGui import (
    QIcon, QColor, QKeySequence, QFont, QPainter, QPen, QPolygonF, QImage, QPainterPath
)
from qgis.PyQt.QtNetwork import QNetworkRequest, QNetworkAccessManager, QNetworkReply
from qgis.core import (
    QgsRasterLayer, QgsProject, QgsGeometry, QgsWkbTypes,
    QgsRaster, QgsCoordinateTransform, QgsCoordinateReferenceSystem,
    QgsDistanceArea, QgsBlockingNetworkRequest
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand, QgsMapCanvasItem
import math
import os
import json

DEFAULT_DIP_ANGLE = 45.0

# "Sin error" de QgsBlockingNetworkRequest: segun la version de QGIS el valor
# esta en ErrorCode (nuevo) o directamente en la clase (antiguo).
try:
    NETWORK_OK = QgsBlockingNetworkRequest.ErrorCode.NoError
except AttributeError:
    NETWORK_OK = QgsBlockingNetworkRequest.NoError


class AzimuthLabelItem(QgsMapCanvasItem):
    """Etiqueta discreta junto al cursor con la direccion de buzamiento
    (rumbo del trazo de base a techo) del segmento en curso, actualizada en
    vivo. Solo para comparar a ojo con el dato de campo; no corrige nada."""

    def __init__(self, canvas):
        super().__init__(canvas)
        self.map_point = None
        self.text = ""
        self.setZValue(102)
        self.setVisible(False)

    def show_at(self, map_point, text):
        self.map_point = map_point
        self.text = text
        self.setVisible(True)
        self.updatePosition()
        self.update()

    def hide_label(self):
        self.setVisible(False)

    def updatePosition(self):
        if self.map_point is not None:
            self.setPos(self.toCanvasCoordinates(self.map_point))

    def boundingRect(self):
        return QRectF(-10, -40, 100, 40)

    def paint(self, painter, option=None, widget=None):
        if not self.text:
            return
        self.updatePosition()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        font = QFont()
        font.setPointSize(9)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        text_width = (metrics.horizontalAdvance(self.text)
                      if hasattr(metrics, "horizontalAdvance") else metrics.width(self.text))

        padding_x, padding_y = 5, 2
        box_w = text_width + 2 * padding_x
        box_h = metrics.height() + 2 * padding_y
        box = QRectF(10, -10 - box_h, box_w, box_h)   # a la derecha y por encima del cursor

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 190))
        painter.drawRoundedRect(box, 3, 3)

        painter.setPen(QColor(60, 60, 60))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, self.text)


# --- Modo Online: que servicio corresponde a cada punto ---------------------
# Solo se incluyen servicios con datos de 10 m o mejor.
ONLINE_ORDER = ("us", "es", "fr")
ONLINE_TIMEOUT_MS = 20000   # espera maxima por consulta online (20 s)
# Resolucion mostrada junto al cursor en el mapa de cobertura.
ONLINE_SERVICE_NAMES = {
    "us": "USGS 3DEP", "es": "IGN MDT05", "fr": "IGN RGE ALTI",
}
ONLINE_RESOLUTION = {"us": "1-10 m", "es": "5 m", "fr": "up to 1 m"}
# Los contornos estan simplificados: se acepta un punto hasta esta distancia
# (grados, ~3 km) de un contorno, por ejemplo en una costa muy recortada.
ONLINE_TOLERANCE_DEG = 0.03


def load_online_regions():
    """Lee online_regions.json: {codigo: [anillo, ...]} con cada anillo como
    lista de (lon, lat). Devuelve {} si el archivo no esta."""
    path = os.path.join(os.path.dirname(__file__), "online_regions.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    regions = {}
    for code in ("world",) + ONLINE_ORDER:
        regions[code] = [
            [(flat[i], flat[i + 1]) for i in range(0, len(flat), 2)]
            for flat in data.get(code, [])
        ]
    # Los anillos que cruzan el antimeridiano (Rusia, Fiyi...) se "desenrollan"
    # para que no dibujen una linea de lado a lado del mapa.
    for ring in regions["world"]:
        for i in range(1, len(ring)):
            lon, lat = ring[i]
            prev = ring[i - 1][0]
            while lon - prev > 180:
                lon -= 360
            while lon - prev < -180:
                lon += 360
            ring[i] = (lon, lat)
    return regions


def point_in_ring(lon, lat, ring):
    """Punto en poligono (trazado de rayos) en coordenadas lon/lat."""
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def distance_to_ring(lon, lat, ring):
    """Distancia aproximada (en grados) de un punto al borde de un anillo,
    con la longitud corregida por el coseno de la latitud."""
    k = math.cos(math.radians(lat))
    best = float("inf")
    for i in range(len(ring)):
        x1, y1 = ring[i - 1]
        x2, y2 = ring[i]
        ax, ay = (x1 - lon) * k, y1 - lat
        dx, dy = (x2 - x1) * k, y2 - y1
        seg2 = dx * dx + dy * dy
        t = 0.0 if seg2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
        best = min(best, math.hypot(ax + t * dx, ay + t * dy))
    return best


# --- Mapa de cobertura del modo Online ---------------------------------------
# Capa "1 meter" del indice 3DEP del USGS: poligonos donde hay MDT de 1 m.
USGS_1M_EXPORT = (
    "https://index.nationalmap.gov/arcgis/rest/services/3DEPElevationIndex/"
    "MapServer/export"
)
US_BBOX = (-180.0, 17.0, -64.0, 72.0)  # lon/lat aprox. de EEUU (con Alaska y Hawai)


_OVERLAY_CACHE = {}   # huellas de 1 m ya descargadas (se conservan al reabrir el mapa)


class CoverageMap(QWidget):
    """Mapamundi esquematico (equirectangular) con los paises del modo Online.
    Rueda = zoom, arrastrar = mover, doble clic = vista inicial. Al pasar el
    cursor por un pais muestra el servicio y su resolucion. Sobre EEUU dibuja,
    descargada del USGS, la huella de los datos de 1 m."""

    FULL = (-170.0, -58.0, 180.0, 84.0)  # xmin, ymin, xmax, ymax visibles
    WORLD = (-180.0, -60.0, 180.0, 85.0)  # extension dibujada; fuera de ella no hay mapa
    MIN_SPAN = 3.0                        # zoom maximo: ancho minimo de la vista (grados)

    def __init__(self, regions, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self._regions = regions
        # caja (lon/lat) de cada anillo, para no procesar los que no se ven
        self._boxes = {
            code: [self._ring_box(r) for r in rings] for code, rings in regions.items()
        }
        self._view = list(self.FULL)
        self._drag = None
        self._poly_key = None         # vista para la que valen los poligonos en cache
        self._polys = {}
        self._overlay = None          # (QImage, bbox) del ultimo mapa de 1 m
        self._overlay_pending = None  # bbox pedido y aun sin respuesta
        self._canvas_box = None       # zona que se ve en el lienzo de QGIS (lon/lat)
        self._hover = None            # (posicion, texto) de la etiqueta junto al cursor
        self._reply = None
        self._net = QNetworkAccessManager(self)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(600)
        self._timer.timeout.connect(self.request_overlay)
        self._timer.start()

    def _clamp_view(self):
        """Mantiene la vista dentro del mundo y respeta el zoom maximo y minimo:
        no se puede alejar mas que la vista inicial, acercar mas de MIN_SPAN
        grados, ni desplazarse fuera de los limites."""
        fx0, fy0, fx1, fy1 = self.FULL
        x0, y0, x1, y1 = self._view
        w, h = x1 - x0, y1 - y0
        ratio = (fy1 - fy0) / (fx1 - fx0)
        w = min(max(w, self.MIN_SPAN), fx1 - fx0)
        h = w * ratio if abs(h - w * ratio) > 1e-6 else h
        h = min(h, fy1 - fy0)
        x0 = min(max(x0, fx0), fx1 - w)
        y0 = min(max(y0, fy0), fy1 - h)
        self._view = [x0, y0, x0 + w, y0 + h]

    def set_canvas_box(self, box):
        """Zona visible en el lienzo de QGIS, como (lon0, lat0, lon1, lat1)."""
        if box is not None:   # sin salirse del mundo dibujado
            box = (max(box[0], self.WORLD[0]), max(box[1], self.WORLD[1]),
                   min(box[2], self.WORLD[2]), min(box[3], self.WORLD[3]))
            if box[0] >= box[2] or box[1] >= box[3]:
                box = None
        self._canvas_box = box
        self.update()

    @staticmethod
    def _ring_box(ring):
        lons = [p[0] for p in ring]
        lats = [p[1] for p in ring]
        return min(lons), min(lats), max(lons), max(lats)

    # -- geometria ---------------------------------------------------------
    def _fit_view(self):
        """Ajusta la vista para que conserve la proporcion lon:lat 1:1."""
        x0, y0, x1, y1 = self._view
        w, h = max(self.width(), 1), max(self.height(), 1)
        ppd = min(w / (x1 - x0), h / (y1 - y0))   # pixeles por grado
        return x0, y1, ppd, (w - (x1 - x0) * ppd) / 2, (h - (y1 - y0) * ppd) / 2

    def to_screen(self, lon, lat):
        x0, y1, ppd, ox, oy = self._fit_view()
        return QPointF(ox + (lon - x0) * ppd, oy + (y1 - lat) * ppd)

    def to_geo(self, x, y):
        x0, y1, ppd, ox, oy = self._fit_view()
        return x0 + (x - ox) / ppd, y1 - (y - oy) / ppd

    def visible_bbox(self):
        w, h = self.width(), self.height()
        lon0, lat1 = self.to_geo(0, 0)
        lon1, lat0 = self.to_geo(w, h)
        return lon0, lat0, lon1, lat1

    def _visible_polys(self, code):
        """Poligonos en pantalla de los anillos visibles de una capa. Se
        calculan una vez por vista (no en cada repintado ni movimiento del
        raton), y solo para los anillos que caen dentro de la ventana."""
        key = (tuple(self._view), self.width(), self.height())
        if key != self._poly_key:
            self._poly_key = key
            self._polys = {}
        if code not in self._polys:
            lon0, lat0, lon1, lat1 = self.visible_bbox()
            shifts = (-360.0, 0.0, 360.0) if code == "world" else (0.0,)
            polys = []
            for ring, box in zip(self._regions.get(code, []), self._boxes.get(code, [])):
                for shift in shifts:
                    if box[2] + shift < lon0 or box[0] + shift > lon1 or box[3] < lat0 or box[1] > lat1:
                        continue
                    polys.append(QPolygonF([self.to_screen(lon + shift, lat) for lon, lat in ring]))
            self._polys[code] = polys
        return self._polys[code]

    @staticmethod
    def _rect_path(rect):
        path = QPainterPath()
        path.addRect(rect)
        return path

    def _land_path(self):
        """Tierra firme del fondo como trazado de recorte: los paises se
        pintan solo encima de ella, asi sus costas coinciden con el fondo."""
        self._visible_polys("world")   # asegura que la cache vale para esta vista
        if "land_path" not in self._polys:
            path = QPainterPath()
            for poly in self._visible_polys("world"):
                path.addPolygon(poly)
                path.closeSubpath()
            self._polys["land_path"] = path
        return self._polys["land_path"]

    # -- pintado -------------------------------------------------------------
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), self.palette().window())
        corner_a = self.to_screen(self.WORLD[0], self.WORLD[3])
        corner_b = self.to_screen(self.WORLD[2], self.WORLD[1])
        world_rect = QRectF(corner_a, corner_b).intersected(QRectF(self.rect()))
        painter.fillRect(world_rect, QColor("#dbe8f3"))
        painter.setClipRect(world_rect)   # nada se dibuja fuera del mundo
        painter.setPen(QPen(QColor("#b8c4cf"), 0.6))
        painter.setBrush(QColor("#f1f1ee"))
        for poly in self._visible_polys("world"):
            painter.drawPolygon(poly)
        painter.setPen(QPen(QColor("#2e7d5b"), 0.8))
        painter.setBrush(QColor(46, 125, 91, 150))
        painter.setClipPath(self._land_path().intersected(self._rect_path(world_rect)))
        for code in ONLINE_ORDER:
            for poly in self._visible_polys(code):
                painter.drawPolygon(poly)
        painter.setClipRect(world_rect)
        if self._canvas_box is not None:   # donde esta mirando el usuario en QGIS
            a = self.to_screen(self._canvas_box[0], self._canvas_box[3])
            b = self.to_screen(self._canvas_box[2], self._canvas_box[1])
            rect = QRectF(a, b).normalized()
            if rect.width() < 6 or rect.height() < 6:
                rect = QRectF(rect.center().x() - 3, rect.center().y() - 3, 6, 6)
            painter.setPen(QPen(QColor("#d32f2f"), 1.6))
            painter.setBrush(QColor(211, 47, 47, 40))
            painter.drawRect(rect)
        painter.setClipping(False)
        if self._hover is not None:
            pos, text = self._hover
            font = painter.font()
            font.setPointSizeF(max(font.pointSizeF(), 8.0))
            font.setBold(True)
            painter.setFont(font)
            box = QRectF(painter.fontMetrics().boundingRect(text))
            box = box.adjusted(-6, -3, 6, 3)
            x = pos.x() + 14
            if x + box.width() > self.width() - 2:      # no salirse por la derecha
                x = pos.x() - 14 - box.width()
            x = min(max(x, 2), max(self.width() - box.width() - 2, 2))
            y = min(max(pos.y() + 14, 2), self.height() - box.height() - 2)
            box.moveTo(x, y)
            painter.setPen(QPen(QColor("#2e7d5b"), 1))
            painter.setBrush(QColor(255, 255, 255, 240))
            painter.drawRoundedRect(box, 4, 4)
            painter.setPen(QColor("#1b3a2c"))
            painter.drawText(box, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.end()

    # -- raton -----------------------------------------------------------------
    @staticmethod
    def _pos(event):
        return event.position() if hasattr(event, "position") else QPointF(event.pos())

    def code_at(self, pos):
        for code in ONLINE_ORDER:
            for poly in self._visible_polys(code):
                if poly.containsPoint(pos, Qt.FillRule.OddEvenFill):
                    return code
        return None

    def mouseMoveEvent(self, event):
        pos = self._pos(event)
        if self._drag is not None:
            lon, lat = self.to_geo(pos.x(), pos.y())
            dlon, dlat = self._drag[0] - lon, self._drag[1] - lat
            x0, y0, x1, y1 = self._view
            self._view = [x0 + dlon, y0 + dlat, x1 + dlon, y1 + dlat]
            self._clamp_view()
            self.update()
            self._timer.start()
            return
        code = self.code_at(pos)
        self._hover = (pos, self.label_for(code, pos)) if code else None
        self.update()

    def leaveEvent(self, event):
        self._hover = None
        self.update()

    def resolution_at(self, code, lon, lat):
        """Resolucion en un punto. En EEUU distingue 1 m de 10 m mirando la
        huella descargada del USGS (sin dibujarla); si esa huella no cubre el
        punto, da el rango general."""
        resolution = ONLINE_RESOLUTION[code]
        if code == "us" and self._overlay is not None:
            image, bbox = self._overlay
            if bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]:
                px = int((lon - bbox[0]) / (bbox[2] - bbox[0]) * (image.width() - 1))
                py = int((bbox[3] - lat) / (bbox[3] - bbox[1]) * (image.height() - 1))
                resolution = "1 m" if image.pixelColor(px, py).alpha() > 0 else "10 m"
        return resolution

    def label_for(self, code, pos):
        """Texto junto al cursor: servicio de alturas y resolucion."""
        lon, lat = self.to_geo(pos.x(), pos.y())
        return f"{ONLINE_SERVICE_NAMES[code]} \u00b7 {self.resolution_at(code, lon, lat)}"

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = self._pos(event)
            self._drag = self.to_geo(pos.x(), pos.y())

    def mouseReleaseEvent(self, event):
        self._drag = None

    def mouseDoubleClickEvent(self, event):
        self._view = list(self.FULL)
        self.update()
        self._timer.start()

    def wheelEvent(self, event):
        pos = self._pos(event)
        lon, lat = self.to_geo(pos.x(), pos.y())
        factor = 0.8 if event.angleDelta().y() > 0 else 1.25
        x0, y0, x1, y1 = self._view
        # El factor se limita antes de aplicarlo: asi, al tocar el tope de zoom
        # (o la vista inicial), la rueda deja de hacer efecto en vez de
        # desplazar la vista hacia el cursor.
        span = x1 - x0
        factor = min(max(factor, self.MIN_SPAN / span), (self.FULL[2] - self.FULL[0]) / span)
        new = [lon + (x0 - lon) * factor, lat + (y0 - lat) * factor,
               lon + (x1 - lon) * factor, lat + (y1 - lat) * factor]
        self._view = new
        self._clamp_view()
        self.update()
        self._timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._timer.start()

    # -- huella de 1 m de EEUU -------------------------------------------------
    def request_overlay(self):
        """Pide al USGS la huella de 1 m, solo del trozo de EEUU que se ve y
        con una imagen del tamano justo que ocupa en pantalla (asi el servidor
        trabaja lo minimo). Si el servicio no responde, no se dibuja nada."""
        if self._reply is not None:      # cancela la peticion anterior
            self._reply.abort()
            self._reply = None
        lon0, lat0, lon1, lat1 = self.visible_bbox()
        bbox = (max(lon0, US_BBOX[0]), max(lat0, US_BBOX[1]), min(lon1, US_BBOX[2]), min(lat1, US_BBOX[3]))
        if bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
            self._overlay = None
            self._overlay_pending = None
            self.update()
            return
        a, b = self.to_screen(bbox[0], bbox[3]), self.to_screen(bbox[2], bbox[1])
        w, h = max(int(b.x() - a.x()), 16), max(int(b.y() - a.y()), 16)
        bbox = tuple(round(v, 2) for v in bbox)
        key = (bbox, w, h)
        if key in _OVERLAY_CACHE:
            self._overlay = _OVERLAY_CACHE[key]
            self._overlay_pending = None
            self.update()
            return
        url = (
            f"{USGS_1M_EXPORT}?bbox={bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}"
            f"&bboxSR=4326&imageSR=4326&size={w},{h}&format=png32"
            "&transparent=true&layers=show:1&f=image"
        )
        self._overlay_pending = key
        request = QNetworkRequest(QUrl(url))
        if hasattr(request, "setTransferTimeout"):   # Qt 5.15 o superior
            request.setTransferTimeout(25000)
        reply = self._net.get(request)
        self._reply = reply
        reply.finished.connect(lambda r=reply, k=key: self._overlay_done(r, k))
        self.update()

    def _overlay_done(self, reply, key):
        data = bytes(reply.readAll())
        failed = reply.error() != QNetworkReply.NetworkError.NoError
        reply.deleteLater()
        if self._reply is reply:
            self._reply = None
        if key != self._overlay_pending:   # respuesta de una vista antigua
            return
        self._overlay_pending = None
        if not failed:
            image = QImage.fromData(data)
            if not image.isNull():
                image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
                painter = QPainter(image)   # se recolorea con nuestro color
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
                painter.fillRect(image.rect(), QColor(27, 94, 63, 235))
                painter.end()
                self._overlay = (image, key[0])
                if len(_OVERLAY_CACHE) > 12:
                    _OVERLAY_CACHE.pop(next(iter(_OVERLAY_CACHE)))
                _OVERLAY_CACHE[key] = self._overlay
        self.update()


class CoverageWindow(QDialog):
    """Ventana pequena con el mapa de cobertura del modo Online. Marca en rojo
    la zona que se ve en el lienzo de QGIS, y se actualiza al moverlo."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setAttribute(Qt.WidgetAttribute.WA_WindowPropagation, True)   # hereda la fuente
        self.setWindowTitle("Online coverage")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.map = CoverageMap(load_online_regions(), self)
        layout.addWidget(self.map)
        # Tamano fijo con la proporcion exacta del mapa: sin franjas vacias.
        fx0, fy0, fx1, fy1 = CoverageMap.FULL
        self.setFixedSize(480, round(480 * (fy1 - fy0) / (fx1 - fx0)))
        self.iface.mapCanvas().extentsChanged.connect(self.update_canvas_box)
        self.update_canvas_box()

    def update_canvas_box(self):
        canvas = self.iface.mapCanvas()
        try:
            transform = QgsCoordinateTransform(
                canvas.mapSettings().destinationCrs(),
                QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance())
            r = transform.transformBoundingBox(canvas.extent())
            box = (r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum())
        except Exception:   # CRS raro o extension fuera de rango: no se marca
            box = None
        self.map.set_canvas_box(box)

    def closeEvent(self, event):
        try:
            self.iface.mapCanvas().extentsChanged.disconnect(self.update_canvas_box)
        except TypeError:
            pass
        super().closeEvent(event)


class StratigraphicThicknessDialog(QDialog):
    """Ventana principal del plugin."""

    def __init__(self, iface):
        super().__init__()
        self.iface = iface
        # Fuente fija y discreta: asi no depende del tamano de letra del sistema
        # o de QGIS. Los cuadros de dialogo (dip, elevacion) y el mapa de
        # cobertura se abren con esta misma fuente.
        base_font = self.font()
        base_font.setPointSizeF(9.0)
        self.setFont(base_font)
        self.setWindowTitle("Stratigraphic Thickness Calculator")
        self.setLayout(QVBoxLayout())
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)

        self.settings = QSettings("EHU", "StratigraphicThicknessCalculator")

        # Estado de la medicion en curso
        self.line_points = []       # todos los puntos clicados de la traza
        self.point_elevations = []  # elevacion de cada punto (dem/manual/none), en paralelo a line_points
        self.segments = []          # un dict por cada segmento ya cerrado
        self.last_alpha_used = DEFAULT_DIP_ANGLE
        self.last_manual_elevation = 0.0
        self.is_geographic_crs = False
        self.last_thickness_negative = False
        self.online_source_code = None   # servicio online que respondio ('us', 'es', 'fr')
        self._coverage_window = None     # mapa de cobertura del modo Online
        self._online_regions = None      # contornos para elegir servicio (carga perezosa)
        self._online_network_error = False
        self._fetching = False           # consulta online en curso (aviso "Fetching...")

        self._build_ui()
        self._build_map_tools()

        self.load_rasters()
        self.load_preferences()
        self.check_crs_warning()
        self.on_elevation_source_changed()
        # Tamano fijo y compacto: todo lo que cambia (aviso, ajuste de la fuente)
        # reserva su hueco, asi que la ventana no se mueve al usarla.
        self.setFixedWidth(300)
        self.adjustSize()
        self.setFixedHeight(self.sizeHint().height())

        # Mantener el combo de DEM al dia si se anaden/quitan capas
        QgsProject.instance().layersAdded.connect(self.on_layers_changed)
        QgsProject.instance().layersRemoved.connect(self.on_layers_changed)
        self.iface.mapCanvas().destinationCrsChanged.connect(self.check_crs_warning)
        self.iface.mapCanvas().xyCoordinates.connect(self.update_temp_line)

    # ------------------------------------------------------------------
    # Construccion de la interfaz
    # ------------------------------------------------------------------

    # Estilos reutilizables para la píldora de aviso (solo una a la vez)
    PILL_AMBER = ("background-color:#fdf2e3; border:1px solid #b9770e; border-radius:6px; "
                  "padding:4px 8px; color:#b9770e; font-weight:bold; font-size:11px;")
    PILL_BLUE = ("background-color:#eaf2f8; border:1px solid #2980b9; border-radius:6px; "
                 "padding:4px 8px; color:#2980b9; font-weight:bold; font-size:11px;")
    PILL_RED = ("background-color:#fdecea; border:1px solid #c0392b; border-radius:6px; "
                "padding:4px 8px; color:#c0392b; font-weight:bold; font-size:11px;")

    def _build_ui(self):
        layout = self.layout()
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        label_source = QLabel("Elevation source")
        # Sin hoja de estilo (solo paleta) para que use exactamente la misma
        # fuente que el resto de controles (p. ej. el checkbox).
        src_font = QFont(self.font())
        label_source.setFont(src_font)
        pal = label_source.palette()
        pal.setColor(label_source.foregroundRole(), QColor("#000000"))
        label_source.setPalette(pal)
        layout.addWidget(label_source)

        # Fuente de elevacion y, en la misma fila, su ajuste propio (capa DEM,
        # boton del mapa de cobertura o nada). Una pagina siempre ocupa el mismo
        # sitio, asi la ventana no cambia de tamano al cambiar de modo.
        self.combo_elevation_source = QComboBox()
        self.combo_elevation_source.addItem("DEM layer", "dem")
        self.combo_elevation_source.addItem("Online", "online")
        self.combo_elevation_source.addItem("Manual elevation", "manual")
        self.combo_elevation_source.addItem("No elevation", "none")
        self.combo_elevation_source.currentIndexChanged.connect(self.on_elevation_source_changed)

        self.combo_dem = QComboBox()
        self.combo_dem.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_dem.setMinimumContentsLength(8)
        self.combo_dem.setToolTip("DEM layer")
        self.button_coverage = QPushButton("Coverage")
        self.button_coverage.setToolTip("Show where online elevation data is available")
        self.button_coverage.clicked.connect(lambda: self.show_coverage_window(True))
        self.source_stack = QStackedWidget()
        self.source_stack.addWidget(self.combo_dem)         # 0: DEM
        self.source_stack.addWidget(self.button_coverage)   # 1: Online
        self.source_stack.addWidget(QWidget())              # 2: sin ajuste

        source_row = QHBoxLayout()
        source_row.addWidget(self.combo_elevation_source, 1)
        source_row.addWidget(self.source_stack, 1)
        layout.addLayout(source_row)

        # Modo subhorizontal: para capas con buzamiento muy bajo, en vez de
        # trazar una linea con angulo, se toma directamente la diferencia de
        # cota entre el punto de base y el de techo (mismo resultado que da
        # la formula general cuando el buzamiento tiende a 0).
        self.checkbox_subhorizontal = QCheckBox("(Sub)horizontal mode (dip \u22645\u00ba)")
        self.checkbox_subhorizontal.stateChanged.connect(self.update_status_pill)
        layout.addWidget(self.checkbox_subhorizontal)

        # Una unica pildora de aviso: nunca se muestra mas de un mensaje a
        # la vez (prioridad: espesor negativo > sin alturas > subhorizontal
        # > CRS geografico), asi se evita el solape de varios avisos.
        self.label_status_pill = QLabel("")
        self.label_status_pill.setFixedHeight(24)   # hueco fijo: no mueve el resto
        layout.addWidget(self.label_status_pill)

        # Base / techo / distancia del ultimo segmento, en una sola linea
        self.label_segment_info = QLabel("Base: -   Top: -   Distance: -")
        self.label_segment_info.setStyleSheet("color: #000; font-size: 11px;")
        layout.addWidget(self.label_segment_info)

        self.list_segments = QListWidget()
        self.list_segments.setFixedHeight(72)
        self.list_segments.setToolTip("Double-click a segment to edit its dip angle.")
        self.list_segments.itemDoubleClicked.connect(self.edit_segment_dip)
        layout.addWidget(self.list_segments)

        self.label_total = QLabel("TOTAL THICKNESS: -")
        self.label_total.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label_total.setStyleSheet(
            "background-color:#eaf2f8; border:1px solid #2980b9; border-radius:6px; "
            "padding:5px; font-weight:bold; font-size:14px; color:#1b4f72;"
        )
        layout.addWidget(self.label_total)

        # Solo los atajos; el resto de instrucciones va en el "about" de metadata.txt
        instructions = QLabel("\u232b Backspace to undo  \u00b7  \U0001F5B1\ufe0f Right-click to reset")
        instructions.setAlignment(Qt.AlignmentFlag.AlignCenter)
        instructions.setStyleSheet("font-style: italic; color: #777; font-size: 11px;")
        layout.addWidget(instructions)

    def _build_map_tools(self):
        self.map_tool = QgsMapToolEmitPoint(self.iface.mapCanvas())
        self.map_tool.canvasClicked.connect(self.get_point)
        self.map_tool.setCursor(Qt.CursorShape.CrossCursor)

        # Colores: azul para la traza, naranja para los puntos (el rojo se
        # deja libre para los avisos, así no se confunden con "algo va mal").
        line_color = QColor("#2980b9")
        point_color = QColor("#e67e22")
        halo_color = QColor(255, 255, 255, 235)

        # Halo blanco debajo de la línea, para que se lea sobre cualquier capa
        self.rubber_band_line_halo = QgsRubberBand(self.iface.mapCanvas(), QgsWkbTypes.GeometryType.LineGeometry)
        self.rubber_band_line_halo.setColor(halo_color)
        self.rubber_band_line_halo.setWidth(4)

        self.rubber_band_line = QgsRubberBand(self.iface.mapCanvas(), QgsWkbTypes.GeometryType.LineGeometry)
        self.rubber_band_line.setColor(line_color)
        self.rubber_band_line.setWidth(2)

        # Halo blanco debajo de cada punto, mismo motivo
        self.rubber_band_points_halo = QgsRubberBand(self.iface.mapCanvas(), QgsWkbTypes.GeometryType.PointGeometry)
        self.rubber_band_points_halo.setColor(halo_color)
        self.rubber_band_points_halo.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
        self.rubber_band_points_halo.setIconSize(10)

        self.rubber_band_points = QgsRubberBand(self.iface.mapCanvas(), QgsWkbTypes.GeometryType.PointGeometry)
        self.rubber_band_points.setColor(point_color)
        self.rubber_band_points.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
        self.rubber_band_points.setIconSize(7)

        # Línea de vista previa: punteada ("suspensiva") pero con contraste
        # suficiente para verse bien sobre cualquier capa base.
        self.rubber_band_temp = QgsRubberBand(self.iface.mapCanvas(), QgsWkbTypes.GeometryType.LineGeometry)
        self.rubber_band_temp.setColor(QColor("#f5d547"))
        self.rubber_band_temp.setWidth(1)
        self.rubber_band_temp.setLineStyle(Qt.PenStyle.DashLine)

        # Etiqueta de rumbo en vivo, junto al cursor mientras se traza
        self.azimuth_label = AzimuthLabelItem(self.iface.mapCanvas())

        # Deshacer con Backspace / Supr, aunque el foco este en el mapa
        for key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.activated.connect(self.undo_last_point)

    # ------------------------------------------------------------------
    # DEM / preferencias
    # ------------------------------------------------------------------

    def on_layers_changed(self, *args):
        current_layer = self.combo_dem.currentData()
        self.load_rasters()
        if current_layer is not None:
            for i in range(self.combo_dem.count()):
                if self.combo_dem.itemData(i) == current_layer:
                    self.combo_dem.setCurrentIndex(i)
                    break

    def load_rasters(self):
        self.combo_dem.clear()
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer, QgsRasterLayer):
                self.combo_dem.addItem(layer.name(), layer)

    def load_preferences(self):
        last_dem = self.settings.value("last_dem", "")
        if last_dem:
            index = self.combo_dem.findText(last_dem)
            if index >= 0:
                self.combo_dem.setCurrentIndex(index)

        try:
            self.last_alpha_used = float(self.settings.value("last_alpha", DEFAULT_DIP_ANGLE))
        except (TypeError, ValueError):
            self.last_alpha_used = DEFAULT_DIP_ANGLE

        # Fuente de elevacion y modo (sub)horizontal de la ultima vez. Se
        # restauran sin disparar las senales; el ajuste final de la interfaz
        # lo hace on_elevation_source_changed() justo despues.
        index = self.combo_elevation_source.findData(self.settings.value("last_source", "dem"))
        self.combo_elevation_source.blockSignals(True)
        self.combo_elevation_source.setCurrentIndex(index if index >= 0 else 0)
        self.combo_elevation_source.blockSignals(False)
        self.checkbox_subhorizontal.blockSignals(True)
        subhorizontal = str(self.settings.value("last_subhorizontal", "false")).lower() == "true"
        self.checkbox_subhorizontal.setChecked(subhorizontal)
        self.checkbox_subhorizontal.blockSignals(False)

    def save_preferences(self):
        self.settings.setValue("last_dem", self.combo_dem.currentText())
        self.settings.setValue("last_alpha", self.last_alpha_used)
        self.settings.setValue("last_source", self.combo_elevation_source.currentData())
        self.settings.setValue("last_subhorizontal", self.checkbox_subhorizontal.isChecked())

    def check_crs_warning(self):
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        self.is_geographic_crs = canvas_crs.isGeographic()
        self.update_status_pill()

    def update_status_pill(self, *args):
        """Muestra como maximo un aviso a la vez, con prioridad: espesor
        negativo > sin alturas > fuente online > subhorizontal > CRS
        geografico. Evita que
        varios avisos se solapen o compitan por espacio. En modo online la
        pildora indica que servicio contesto y con que resolucion."""
        mode = self.combo_elevation_source.currentData()
        if self._fetching:
            text, style = "\u23f3 Fetching elevation\u2026", self.PILL_BLUE
        elif self.last_thickness_negative:
            text, style = "\u26a0\ufe0f Negative thickness", self.PILL_RED
        elif mode == "none":
            text, style = "\u26a0\ufe0f Rough estimate, flat terrain considered", self.PILL_AMBER
        elif self.checkbox_subhorizontal.isChecked():
            text, style = "\u2139\ufe0f Elevation difference only", self.PILL_BLUE
        elif self.is_geographic_crs:
            text, style = "\u26a0\ufe0f Geographic CRS \u00b7 distances in meters", self.PILL_AMBER
        else:
            text, style = "", ""

        self.label_status_pill.setText(text)
        self.label_status_pill.setStyleSheet(style)

    def on_elevation_source_changed(self, *args):
        """Ajusta la interfaz al modo de elevacion elegido: DEM, manual,
        online, o ninguna (estimacion en bruto). Cambiar de modo reinicia la
        medicion en curso para no mezclar fuentes de altura a medio camino."""
        mode = self.combo_elevation_source.currentData()

        self.source_stack.setCurrentIndex({"dem": 0, "online": 1}.get(mode, 2))

        self.online_source_code = None
        self.show_coverage_window(False)

        # Sin alturas, el modo (sub)horizontal no tiene sentido (depende
        # por completo de la diferencia de cota): se desactiva y desmarca.
        no_elevation = (mode == "none")
        self.checkbox_subhorizontal.setDisabled(no_elevation)
        if no_elevation:
            self.checkbox_subhorizontal.setChecked(False)

        self.update_status_pill()

        if self.line_points or self.segments:
            self.reset_measurement()

    def show_coverage_window(self, show):
        """Abre (o cierra) el mapa de cobertura junto a esta ventana."""
        if not show:
            if self._coverage_window is not None:
                self._coverage_window.close()
            return
        if self._coverage_window is None:
            self._coverage_window = CoverageWindow(self.iface, self)
        self._coverage_window.move(self.frameGeometry().right() + 8, self.frameGeometry().top())
        self._coverage_window.show()
        self._coverage_window.raise_()

    def ask_number(self, title, label, value, minimum, maximum, decimals=1):
        """Cuadro para pedir un numero, con la misma fuente que la calculadora
        (los de Qt se abririan con la fuente del sistema, mucho mas grande)."""
        box = QInputDialog(self)
        box.setFont(self.font())
        box.setWindowTitle(title)
        box.setLabelText(label)
        box.setInputMode(QInputDialog.InputMode.DoubleInput)
        box.setDoubleRange(minimum, maximum)
        box.setDoubleDecimals(decimals)
        box.setDoubleValue(value)
        ok = box.exec() == QDialog.DialogCode.Accepted
        return box.doubleValue(), ok

    def get_or_ask_elevation(self, point, prompt_label):
        """Devuelve la elevacion de un punto segun el modo actual: leida
        del DEM, preguntada al usuario, o 0.0 en modo sin alturas. Devuelve
        None si el usuario cancela o falta algo (DEM no seleccionado)."""
        mode = self.combo_elevation_source.currentData()

        if mode == "none":
            return 0.0

        if mode == "manual":
            value, ok = self.ask_number(
                "Elevation", prompt_label,
                self.last_manual_elevation, -500.0, 9000.0
            )
            if not ok:
                return None
            self.last_manual_elevation = value
            return value

        if mode == "online":
            return self.get_elevation_online(point)

        # mode == "dem"
        dem_layer = self.combo_dem.currentData()
        if dem_layer is None:
            QMessageBox.warning(self, "Error", "Please select a DEM layer.")
            return None
        return self.get_height_from_dem(dem_layer, point)

    # ------------------------------------------------------------------
    # Manejo de clics / traza acumulada
    # ------------------------------------------------------------------

    def get_point(self, point, button):
        if button == Qt.MouseButton.LeftButton:
            self.add_point(point)
        elif button == Qt.MouseButton.RightButton:
            self.reset_measurement()

    def add_point(self, point):
        """Anade un punto a la traza. El primer punto de toda la traza solo
        registra su elevacion (no hay segmento que cerrar todavia). A partir
        del segundo, se pregunta primero su elevacion (top) y despues el
        buzamiento del segmento (salvo en modo subhorizontal)."""
        self.azimuth_label.hide_label()
        self.rubber_band_temp.reset()   # fuera la vista previa: ya no hay nada que solapar

        if not self.line_points:
            elevation = self.get_or_ask_elevation(point, "Base elevation (m):")
            if elevation is None:
                return  # cancelado, o falta DEM: no se registra el punto
            self.point_elevations.append(elevation)
            self.line_points.append(point)
            self.rubber_band_points.addPoint(point)
            self.rubber_band_points_halo.addPoint(point)
            self.draw_line()
            return

        last_point = self.line_points[-1]
        if point == last_point:
            QMessageBox.warning(self, "Error", "Please click a different point.")
            return

        elevation = self.get_or_ask_elevation(point, "Top elevation (m):")
        if elevation is None:
            return  # cancelado, o falta DEM: no se anade nada

        segment_number = len(self.segments) + 1
        subhorizontal = self.checkbox_subhorizontal.isChecked()

        if subhorizontal:
            # Sin pregunta de angulo: se fija a 0 grados, que es
            # exactamente el limite al que converge la formula general
            # (el resultado pasa a ser techo - base, sin depender de d).
            alpha = 0.0
        else:
            alpha, ok = self.ask_number(
                f"Segment {segment_number}",
                "Dip of the strata (degrees):",
                self.last_alpha_used, 0.0, 89.9
            )
            if not ok:
                return  # cancelado: no se anade ni el punto ni el segmento
            self.last_alpha_used = alpha

        ai = self.point_elevations[-1]
        af = elevation
        d = self.get_horizontal_distance_m(last_point, point)
        segment = self.compute_segment(ai, af, d, alpha)
        segment["start"] = last_point
        segment["end"] = point
        segment["subhorizontal"] = subhorizontal

        self.segments.append(segment)
        self.update_segments_ui()

        self.point_elevations.append(af)
        self.line_points.append(point)
        self.rubber_band_points.addPoint(point)
        self.rubber_band_points_halo.addPoint(point)
        self.draw_line()

    def draw_line(self):
        """Dibuja una línea por cada segmento normal ya cerrado. Los
        segmentos en modo subhorizontal no se conectan con una línea: la
        distancia entre esos dos puntos no interviene en el cálculo, así
        que dibujarla induciría a pensar que sí importa."""
        self.rubber_band_line.reset(QgsWkbTypes.GeometryType.LineGeometry)
        self.rubber_band_line_halo.reset(QgsWkbTypes.GeometryType.LineGeometry)
        parts = [[seg["start"], seg["end"]] for seg in self.segments if not seg.get("subhorizontal")]
        if parts:
            geom = QgsGeometry.fromMultiPolylineXY(parts)
            self.rubber_band_line.setToGeometry(geom, None)
            self.rubber_band_line_halo.setToGeometry(geom, None)

    def get_dip_direction_degrees(self, start_point, end_point):
        """Rumbo del trazo, de base a techo. Si el trazo va perpendicular a la
        estratificacion (como pide el metodo), coincide con la direccion de
        buzamiento, asi que se puede comparar directamente con el dato de
        campo."""
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        distance_area = QgsDistanceArea()
        distance_area.setSourceCrs(canvas_crs, QgsProject.instance().transformContext())
        distance_area.setEllipsoid(QgsProject.instance().ellipsoid())
        bearing_rad = distance_area.bearing(start_point, end_point)
        bearing_deg = math.degrees(bearing_rad) % 360
        return bearing_deg

    def update_temp_line(self, point):
        """Línea discontinua de vista previa hasta el cursor, con la
        direccion de buzamiento en vivo junto al propio cursor
        (solo para verificar a ojo que el trazo va perpendicular a la
        estratificación, comparándolo con el dato de brújula; no corrige
        nada). No se muestra en modo subhorizontal, donde el segundo clic
        puede ir en cualquier sitio y la dirección no tiene significado."""
        if self.line_points and not self.checkbox_subhorizontal.isChecked():
            last_point = self.line_points[-1]
            self.rubber_band_temp.reset()
            temp_line = QgsGeometry.fromPolylineXY([last_point, point])
            self.rubber_band_temp.setToGeometry(temp_line, None)

            if point != last_point:
                dip_direction = self.get_dip_direction_degrees(last_point, point)
                self.azimuth_label.show_at(point, f"{dip_direction:03.0f}\u00b0")
            else:
                self.azimuth_label.hide_label()
        else:
            self.rubber_band_temp.reset()
            self.azimuth_label.hide_label()

    def undo_last_point(self):
        if not self.isVisible() or not self.line_points:
            return

        self.line_points.pop()
        if self.point_elevations:
            self.point_elevations.pop()

        self.rubber_band_points.reset(QgsWkbTypes.GeometryType.PointGeometry)
        self.rubber_band_points_halo.reset(QgsWkbTypes.GeometryType.PointGeometry)
        for p in self.line_points:
            self.rubber_band_points.addPoint(p)
            self.rubber_band_points_halo.addPoint(p)

        if self.segments:
            self.segments.pop()
            self.update_segments_ui()

        self.draw_line()
        self.rubber_band_temp.reset()
        self.refresh_last_segment_labels()

    def refresh_last_segment_labels(self):
        """Actualiza la línea de Base/Top/Distancia con el último segmento
        que quede tras un undo (o la deja vacía si no queda ninguno)."""
        if self.segments:
            last = self.segments[-1]
            no_elevation = (self.combo_elevation_source.currentData() == "none")
            self._set_segment_info_text(last["ai"], last["af"], last["d"],
                                        last.get("subhorizontal"), hide_elevations=no_elevation)
            self._apply_thickness_style(last["ST"])
        else:
            self.label_segment_info.setText("Base: -   Top: -   Distance: -")
            self.last_thickness_negative = False
            self.update_status_pill()

    def reset_measurement(self):
        self.line_points = []
        self.point_elevations = []
        self.segments = []
        self.label_segment_info.setText("Base: -   Top: -   Distance: -")
        self.last_thickness_negative = False
        self.online_source_code = None
        self.update_status_pill()
        self.list_segments.clear()
        self.label_total.setText("TOTAL THICKNESS: -")
        self.rubber_band_line.reset(QgsWkbTypes.GeometryType.LineGeometry)
        self.rubber_band_line_halo.reset(QgsWkbTypes.GeometryType.LineGeometry)
        self.rubber_band_points.reset(QgsWkbTypes.GeometryType.PointGeometry)
        self.rubber_band_points_halo.reset(QgsWkbTypes.GeometryType.PointGeometry)
        self.rubber_band_temp.reset(QgsWkbTypes.GeometryType.LineGeometry)
        self.azimuth_label.hide_label()

    # ------------------------------------------------------------------
    # Cálculo
    # ------------------------------------------------------------------

    def _set_segment_info_text(self, ai, af, d, subhorizontal=False, hide_elevations=False):
        distance_text = "n/a" if subhorizontal else f"{d:.2f} m"
        if hide_elevations:
            self.label_segment_info.setText(f"Base: n/a   Top: n/a   Distance: {distance_text}")
        else:
            self.label_segment_info.setText(f"Base: {ai:.2f} m   Top: {af:.2f} m   Distance: {distance_text}")

    def _apply_thickness_style(self, ST):
        """Registra si el ultimo espesor calculado es negativo (senal de que
        el orden de los clics, base -> techo, esta invertido)."""
        self.last_thickness_negative = (ST < 0)
        self.update_status_pill()

    def compute_segment(self, ai, af, d, alpha):
        """Calcula el espesor de un segmento a partir de alturas y distancia
        ya resueltas (por el DEM, a mano, o 0.0 en modo sin alturas)."""
        alpha_rad = math.radians(alpha)
        delta_h = ai - af

        # ST = d * sin(alpha) - delta_h * cos(alpha)
        # En modo subhorizontal alpha=0, por lo que sin(0)=0 y el término
        # de distancia desaparece del todo: ST = af - ai, sin importar d.
        # En modo "sin alturas" ai=af=0, asi que solo queda ST = d*sin(alpha).
        ST = d * math.sin(alpha_rad) - delta_h * math.cos(alpha_rad)

        no_elevation = (self.combo_elevation_source.currentData() == "none")
        self._set_segment_info_text(ai, af, d, hide_elevations=no_elevation)
        self._apply_thickness_style(ST)

        return {"alpha": alpha, "ai": ai, "af": af, "d": d, "ST": ST}

    def edit_segment_dip(self, item):
        """Doble clic en un segmento de la lista: permite corregir su
        buzamiento sin tener que deshacer los segmentos posteriores."""
        index = self.list_segments.row(item)
        if index < 0 or index >= len(self.segments):
            return

        seg = self.segments[index]
        new_alpha, ok = self.ask_number(
            f"Edit segment {index + 1}",
            "Dip of the strata (degrees):",
            seg["alpha"], 0.0, 89.9
        )
        if not ok:
            return

        alpha_rad = math.radians(new_alpha)
        delta_h = seg["ai"] - seg["af"]
        seg["alpha"] = new_alpha
        seg["ST"] = seg["d"] * math.sin(alpha_rad) - delta_h * math.cos(alpha_rad)
        seg["subhorizontal"] = (new_alpha == 0.0)
        self.last_alpha_used = new_alpha

        self.update_segments_ui()
        self.draw_line()  # el segmento puede haber cambiado de subhorizontal a normal, o viceversa

        if index == len(self.segments) - 1:
            self.refresh_last_segment_labels()

    def update_segments_ui(self):
        self.list_segments.clear()
        total_ST = 0.0

        for i, seg in enumerate(self.segments, start=1):
            total_ST += seg["ST"]
            if seg.get("subhorizontal"):
                text = f"Seg {i}: subhorizontal   ST={seg['ST']:.2f} m"
            else:
                text = f"Seg {i}: \u03b1={seg['alpha']:.1f}\u00b0  d={seg['d']:.1f} m  ST={seg['ST']:.2f} m"
            item = QListWidgetItem(text)
            if seg["ST"] < 0:
                item.setForeground(QColor("#c0392b"))
            self.list_segments.addItem(item)

        self.label_total.setText(f"TOTAL THICKNESS: {total_ST:.2f} m")

    # ------------------------------------------------------------------
    # DEM / geometria auxiliares
    # ------------------------------------------------------------------

    def get_horizontal_distance_m(self, start_point, end_point):
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        distance_area = QgsDistanceArea()
        distance_area.setSourceCrs(canvas_crs, QgsProject.instance().transformContext())
        distance_area.setEllipsoid(QgsProject.instance().ellipsoid())
        return distance_area.measureLine(start_point, end_point)

    # ------------------------------------------------------------------
    # Modo online: consulta de altura a servicios oficiales en vivo
    # ------------------------------------------------------------------

    def point_to_wgs84(self, point):
        """Convierte un punto del CRS del canvas a longitud/latitud WGS84,
        que es lo que piden todos los servicios online soportados."""
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        if canvas_crs == wgs84:
            return point.x(), point.y()
        transform = QgsCoordinateTransform(canvas_crs, wgs84, QgsProject.instance())
        p = transform.transform(point)
        return p.x(), p.y()

    def _fetch_json(self, url, method="GET", post_body=None):
        """Peticion HTTP bloqueante (via el gestor de red de QGIS, que
        respeta la configuracion de proxy del usuario). Devuelve el JSON ya
        parseado, o None si algo falla. No muestra avisos: de eso se encarga
        get_elevation_online una vez probados todos los servicios."""
        request = QNetworkRequest(QUrl(url))
        # Limite de espera corto: si un servicio no responde, que la interfaz
        # no se quede congelada el minuto entero que QGIS espera por defecto.
        if hasattr(request, "setTransferTimeout"):
            request.setTransferTimeout(ONLINE_TIMEOUT_MS)
        blocking_request = QgsBlockingNetworkRequest()

        if method == "POST":
            request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
            body = json.dumps(post_body).encode("utf-8")
            error_code = blocking_request.post(request, body)
        else:
            error_code = blocking_request.get(request)

        if error_code != NETWORK_OK:
            self._online_network_error = True
            return None

        try:
            return json.loads(bytes(blocking_request.reply().content()).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def online_candidates(self, lon, lat):
        """Servicios online que pueden cubrir el punto, del mas probable al
        menos: primero donde cae dentro del contorno del pais, luego los que
        quedan a menos de ONLINE_TOLERANCE_DEG (los contornos estan
        simplificados en costas y fronteras)."""
        if self._online_regions is None:
            self._online_regions = load_online_regions()
        found = []
        for code in ONLINE_ORDER:
            rings = self._online_regions.get(code, [])
            if any(point_in_ring(lon, lat, r) for r in rings):
                found.append((0.0, code))
            elif rings:
                dist = min(distance_to_ring(lon, lat, r) for r in rings)
                if dist <= ONLINE_TOLERANCE_DEG:
                    found.append((dist, code))
        return [code for _dist, code in sorted(found)]

    def get_elevation_online(self, point):
        """Consulta online con aviso "Fetching..." mientras espera (la peticion
        bloquea la interfaz unos instantes, asi que se repinta antes)."""
        self._fetching = True
        self.update_status_pill()
        self.label_status_pill.repaint()
        try:
            return self._get_elevation_online(point)
        finally:
            self._fetching = False
            self.update_status_pill()

    def _get_elevation_online(self, point):
        """Consulta la altura al servicio oficial del pais donde cae el
        punto (EEUU, Espana, Francia y Nueva Gales del Sur: los
        unicos con datos de 10 m o mejor). Fuera de ahi no hay dato online suficientemente bueno."""
        lon, lat = self.point_to_wgs84(point)
        candidates = self.online_candidates(lon, lat)
        if not candidates:
            QMessageBox.warning(
                self, "Online elevation",
                "No online elevation data (10 m or better) for this location. "
                "It is available in the USA, Spain and France.\n\n"
                "Use a DEM layer or enter elevations manually."
            )
            return None

        fetchers = {
            "us": self._elevation_usa_usgs,
            "es": self._elevation_spain_ign,
            "fr": self._elevation_france_ign,
        }
        self._online_network_error = False
        for code in candidates:
            value = fetchers[code](lon, lat)
            if value is not None:
                self.online_source_code = code
                return value

        if self._online_network_error:
            QMessageBox.warning(
                self, "Online elevation",
                "Could not reach the online elevation service. Check your "
                "internet connection, or switch to another elevation source."
            )
        else:
            QMessageBox.warning(
                self, "Online elevation",
                "The online service has no elevation for this point."
            )
        return None

    def _elevation_spain_ign(self, lon, lat):
        """IGN (Espana): proceso getElevation sobre el MDT05 (5 m)."""
        url = "https://api-processes.idee.es/processes/getElevation/execution"
        geom = json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]}
            }]
        })
        body = {
            "inputs": {
                "crs": 4326,
                "formato": "geojson",
                "geom": geom,
                "outputFormat": "array",
                "withCoord": True
            }
        }
        data = self._fetch_json(url, method="POST", post_body=body)
        if data is None:
            return None
        try:
            value = data["values"][0][2]
        except (KeyError, IndexError, TypeError):
            return None
        return None if value is None else float(value)

    def _elevation_france_ign(self, lon, lat):
        """IGN Geoplateforme (Francia): RGE ALTI, hasta 1 m sobre Francia."""
        url = (
            "https://data.geopf.fr/altimetrie/1.0/calcul/alti/rest/elevation.json"
            f"?lon={lon}&lat={lat}&resource=ign_rge_alti_wld"
        )
        data = self._fetch_json(url, method="GET")
        if data is None:
            return None
        try:
            raw = data["elevations"][0]
            value = raw["z"] if isinstance(raw, dict) else raw
            value = float(value)
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return None if value < -1000 else value

    def _elevation_usa_usgs(self, lon, lat):
        """USGS EPQS (EEUU): 3DEP, hasta 1 m con LiDAR y ~10 m en el resto."""
        url = f"https://epqs.nationalmap.gov/v1/json?x={lon}&y={lat}&units=Meters&wkid=4326"
        data = self._fetch_json(url, method="GET")
        if data is None:
            return None
        try:
            value = float(data["value"])
        except (KeyError, TypeError, ValueError):
            return None
        return None if value <= -100000 else value

    def get_height_from_dem(self, dem_layer, point):
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        dem_crs = dem_layer.crs()

        point_in_dem_crs = point
        if canvas_crs != dem_crs:
            try:
                transform = QgsCoordinateTransform(canvas_crs, dem_crs, QgsProject.instance())
                point_in_dem_crs = transform.transform(point)
            except Exception:
                QMessageBox.warning(
                    self, "Error",
                    "Could not reproject the point to the DEM's CRS. "
                    "Check that the DEM has a valid CRS defined."
                )
                return None

        ident = dem_layer.dataProvider().identify(point_in_dem_crs, QgsRaster.IdentifyFormat.IdentifyFormatValue)
        if ident.isValid():
            height = ident.results().get(1)  # banda 1
            if height is not None:
                return float(height)

        QMessageBox.warning(
            self, "Error",
            f"Could not retrieve height for point {point}. "
            "It may fall outside the DEM extent or on a NoData cell."
        )
        return None

    def closeEvent(self, event):
        self.save_preferences()
        self.show_coverage_window(False)
        self.rubber_band_line.reset()
        self.rubber_band_line_halo.reset()
        self.rubber_band_points.reset()
        self.rubber_band_points_halo.reset()
        self.rubber_band_temp.reset()
        self.azimuth_label.hide_label()
        self.iface.mapCanvas().scene().removeItem(self.azimuth_label)
        self.iface.mapCanvas().xyCoordinates.disconnect(self.update_temp_line)
        self.iface.mapCanvas().unsetMapTool(self.map_tool)
        try:
            self.iface.mapCanvas().destinationCrsChanged.disconnect(self.check_crs_warning)
            QgsProject.instance().layersAdded.disconnect(self.on_layers_changed)
            QgsProject.instance().layersRemoved.disconnect(self.on_layers_changed)
        except TypeError:
            pass
        super().closeEvent(event)


class StratigraphicThickness:
    """Clase principal del plugin (registro en el menu/barra de QGIS)."""

    def __init__(self, iface):
        self.iface = iface
        self.dialog = None

    def initGui(self):
        icon_path = os.path.join(os.path.dirname(__file__), "icon.png")
        self.action = QAction(
            QIcon(icon_path),
            "Stratigraphic Thickness",
            self.iface.mainWindow()
        )
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&Stratigraphic Thickness", self.action)

    def unload(self):
        self.iface.removeToolBarIcon(self.action)
        self.iface.removePluginMenu("&Stratigraphic Thickness", self.action)

    def run(self):
        self.dialog = StratigraphicThicknessDialog(self.iface)
        self.dialog.show()
        self.iface.mapCanvas().setMapTool(self.dialog.map_tool)
