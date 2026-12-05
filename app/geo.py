"""Geospatial helpers: Haversine distance, bounding boxes, adaptive tiling."""
from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_KM = 6371.0088
KM_PER_DEG_LAT = 111.32


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


@dataclass(frozen=True)
class BBox:
    south: float
    west: float
    north: float
    east: float

    def split4(self) -> list["BBox"]:
        mlat = (self.south + self.north) / 2
        mlon = (self.west + self.east) / 2
        return [
            BBox(self.south, self.west, mlat, mlon),
            BBox(self.south, mlon, mlat, self.east),
            BBox(mlat, self.west, self.north, mlon),
            BBox(mlat, mlon, self.north, self.east),
        ]

    def nearest_point(self, lat: float, lon: float) -> tuple[float, float]:
        return (min(max(lat, self.south), self.north), min(max(lon, self.west), self.east))

    def intersects_circle(self, lat: float, lon: float, radius_km: float) -> bool:
        nlat, nlon = self.nearest_point(lat, lon)
        return haversine_km(lat, lon, nlat, nlon) <= radius_km

    def overpass(self) -> str:
        return f"{self.south:.6f},{self.west:.6f},{self.north:.6f},{self.east:.6f}"


def circle_bbox(lat: float, lon: float, radius_km: float) -> BBox:
    dlat = radius_km / KM_PER_DEG_LAT
    dlon = radius_km / (KM_PER_DEG_LAT * max(math.cos(math.radians(lat)), 1e-6))
    return BBox(lat - dlat, lon - dlon, lat + dlat, lon + dlon)


def bbox_cells(lat: float, lon: float, radius_km: float, cell_km: float) -> list[BBox]:
    """Fixed grid of cells covering the circle; cells fully outside the circle are dropped."""
    box = circle_bbox(lat, lon, radius_km)
    n = max(1, math.ceil((2 * radius_km) / cell_km))
    dlat = (box.north - box.south) / n
    dlon = (box.east - box.west) / n
    cells = []
    for i in range(n):
        for j in range(n):
            c = BBox(box.south + i * dlat, box.west + j * dlon,
                     box.south + (i + 1) * dlat, box.west + (j + 1) * dlon)
            if c.intersects_circle(lat, lon, radius_km):
                cells.append(c)
    return cells
