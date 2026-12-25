<p align="center"><img src="icon.png" width="96" alt="Stratigraphic Thickness icon"></p>

# Stratigraphic Thickness

A QGIS plugin that estimates the stratigraphic thickness of a sedimentary succession just by clicking on the map.

It automates the classic field-geology trigonometric calculation (the one used with a Jacob's staff or on paper), including the correction for topography:

```
ST = d · sin(dip) + Δh · cos(dip)
```

where `d` is the horizontal distance between the base and the top, `Δh` is their elevation difference and `dip` is the dip of the strata.

## How to use

1. Open **Stratigraphic Thickness Calculator** from the Plugins menu.
2. Choose where the elevations come from (see below).
3. Click the base of the succession on the map, then each point going up. Each click closes a segment and opens a new one with its own dip.
4. Double-click a segment in the list to edit its dip.
5. **Backspace** undoes the last point and **right-click** resets the measurement.

The total thickness is the sum of all segments.

## Elevation source

- **DEM layer:** reads elevations from any raster layer loaded in QGIS. This is the best option, so use your own DEM whenever you can.
- **Online:** queries official national elevation services at each clicked point (USA, Spain and France). The **Coverage** button shows where data is available and its resolution. It is a convenient shortcut when you have no DEM at hand.
- **Manual elevation:** type the elevation of each point.
- **No elevation:** quick estimate on flat terrain.

A (sub)horizontal mode handles beds with a dip of 5° or less directly from the elevation difference.

## Limitations

This is an approximation. It assumes a continuous, undeformed succession, measured roughly perpendicular to the strike of the strata. Measuring carelessly across a folded or faulted succession will give meaningless results, but it will work fine within a single fault-bounded block, or on the limb of a fold, as long as the strata keep a fairly constant strike and dip within the measured segment.

## Installation

Install it from the QGIS Plugin Manager (search for *Stratigraphic Thickness*), or download the latest release from this repository and unzip it into your QGIS plugins folder.

Compatible with QGIS 3 and QGIS 4 (Qt6).

## License

MIT. See [LICENSE](LICENSE).

## Author

Asier Valenzuela ([geoasier](https://github.com/geoasier))
