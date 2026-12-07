#!/usr/bin/env python
from math import atan2, cos, pi, radians, sin, sqrt
import csv
import xml.etree.ElementTree as ET
import seiscomp
import seiscomp.seismology


class HeadlineAlert:

    # 16-point compass directions matching exact original azimuth intervals
    _COMPASS_EN = (
        "N", "NNE", "NE", "ENE",
        "E", "ESE", "SE", "SSE",
        "S", "SSW", "SW", "WSW",
        "W", "WNW", "NW", "NNW",
    )
    _COMPASS_ES = (
        "N", "NNE", "NE", "ENE",
        "E", "ESE", "SE", "SSE",
        "S", "SSO", "SO", "OSO",
        "O", "ONO", "NO", "NNO",
    )

    def __init__(self, dataFile):
        self.dataFile = dataFile
        self.scNamespace = "{http://geofon.gfz-potsdam.de/ns/seiscomp3-schema/0.11}"
        self.capNamespace = "{urn:oasis:names:tc:emergency:cap:1.2}"

    def getEpiLatLonFromDom(self, dom):
        epi = {"lat": 999, "lon": 999}

        ET.register_namespace("", "http://geofon.gfz-potsdam.de/ns/seiscomp3-schema/0.11")
        try:
            root = dom.getroot()
        except AttributeError:
            # Assume dom is already an Element root
            root = dom

        event = root[0].find(self.scNamespace + "event")
        preferredOriginID = event.find(self.scNamespace + "preferredOriginID")[0].text

        origins = root[0].findall(self.scNamespace + "origin")
        preferredOrigin = next(
            (o for o in origins if o.attrib.get("publicID") == preferredOriginID),
            None,
        )

        target_origin = (
            preferredOrigin
            if preferredOrigin is not None
            else root[0].find(self.scNamespace + "origin")
        )
        if target_origin is not None:
            epi["lat"] = float(target_origin.find(self.scNamespace + "latitude")[0].text)
            epi["lon"] = float(target_origin.find(self.scNamespace + "longitude")[0].text)

        return epi

    def replaceHeadline(self, hl, language, dom):
        ET.register_namespace("", "urn:oasis:names:tc:emergency:cap:1.2")

        try:
            root = dom.getroot()
        except AttributeError:
            root = dom

        if root is None:
            return dom

        try:
            infoList = root.findall(self.capNamespace + "info")
            mainInfo = None
            for info in infoList:
                lang_el = info.find(self.capNamespace + "language")
                if lang_el is not None and lang_el.text == language:
                    mainInfo = info
            if mainInfo is not None:
                hl_el = mainInfo.find(self.capNamespace + "headline")
                if hl_el is not None:
                    hl_el.text = hl
        except Exception as e:
            seiscomp.logging.warning(
                "Something went wrong while changing the headline: %s" % e
            )
            seiscomp.logging.warning("Returning the same DOM")

        return dom

    def findNearestPlace(self, data, epi):
        """
        Find the nearest city dictionary in `data` to epicenter `epi = {'lat': ..., 'lon': ...}`.
        Uses precomputed radians (if available) and bounding-box prefiltering for fast lookup.
        """
        if not data:
            return None

        try:
            epi_lat = float(epi["lat"])
            epi_lon = float(epi["lon"])
            epi_lat_rad = radians(epi_lat)
            epi_lon_rad = radians(epi_lon)
            cos_epi_lat = cos(epi_lat_rad)

            # Fast path when data was loaded via csvFile2dic with precomputed trig values
            has_precomputed = "_lat_rad" in data[0]

            if has_precomputed:
                # Filter by expanding degree bounding box before computing haversine
                candidates = []
                cos_lat_scale = max(0.15, abs(cos_epi_lat))
                for deg_window in (2.0, 6.0, 15.0, 45.0, 180.0):
                    min_lat = epi_lat - deg_window
                    max_lat = epi_lat + deg_window
                    lon_window = deg_window / cos_lat_scale
                    min_lon = epi_lon - lon_window
                    max_lon = epi_lon + lon_window

                    if deg_window >= 180.0:
                        candidates = data
                    else:
                        candidates = [
                            p
                            for p in data
                            if min_lat <= p["_lat_deg"] <= max_lat
                            and min_lon <= p["_lon_deg"] <= max_lon
                        ]
                    if candidates:
                        break

                best_place = None
                best_a = float("inf")
                for p in candidates:
                    dlat = epi_lat_rad - p["_lat_rad"]
                    dlon = epi_lon_rad - p["_lon_rad"]
                    sin_dlat = sin(dlat * 0.5)
                    sin_dlon = sin(dlon * 0.5)
                    # Monotonic proxy for great-circle distance (avoids sqrt and atan2 in loop)
                    a = sin_dlat * sin_dlat + p["_cos_lat"] * cos_epi_lat * sin_dlon * sin_dlon
                    if a < best_a:
                        best_a = a
                        best_place = p

                return best_place

            # Fallback for external lists without precomputed fields
            return min(
                data,
                key=lambda p: self.distance(
                    [epi_lat, float(p["lat"]), epi_lon, float(p["lon"])]
                ),
            )
        except Exception:
            return None

    def findRegion(self, epiLat, epiLon):
        """Return the Flinn-Engdahl region name in English."""
        try:
            return seiscomp.seismology.Regions.getRegionName(epiLat, epiLon)
        except Exception:
            return ""

    def distance(self, points):
        """Compute great-circle distance in km for points = [refLat, epiLat, refLon, epiLon]."""
        refLat, epiLat, refLon, epiLon = map(radians, points)
        dist_lats = epiLat - refLat
        dist_longs = epiLon - refLon
        a = sin(dist_lats / 2) ** 2 + cos(refLat) * cos(epiLat) * sin(dist_longs / 2) ** 2
        # Clamp `a` to [0.0, 1.0] to guard against floating-point precision drift
        a = min(1.0, max(0.0, a))
        c = 2 * atan2(sqrt(a), sqrt(1.0 - a))
        radius_earth = 6371.0
        return int(round(c * radius_earth))

    def azimuth(self, points):
        """Compute forward azimuth in degrees [0, 360) for points = [refLat, epiLat, refLon, epiLon]."""
        refLat, epiLat, refLon, epiLon = map(radians, points)
        dist_longs = epiLon - refLon
        azRad = atan2(
            sin(dist_longs) * cos(epiLat),
            cos(refLat) * sin(epiLat) - sin(refLat) * cos(epiLat) * cos(dist_longs),
        )
        azDeg = (azRad * 180.0 / pi) % 360.0
        return int(round(azDeg)) % 360

    def direction(self, azVal, language):
        """Map an azimuth angle (0..360) to a 16-wind compass abbreviation."""
        az = azVal % 360
        # Shift by +10 deg so sector 0 covers [350, 10), sector 1 covers [10, 40), etc.
        # Note: original sectors alternate 20-deg cardinal and 30-deg intercardinal spans.
        if az >= 350 or az < 10:
            idx = 0
        elif az < 40:
            idx = 1
        elif az < 50:
            idx = 2
        elif az < 80:
            idx = 3
        elif az < 100:
            idx = 4
        elif az < 130:
            idx = 5
        elif az < 140:
            idx = 6
        elif az < 170:
            idx = 7
        elif az < 190:
            idx = 8
        elif az < 220:
            idx = 9
        elif az < 230:
            idx = 10
        elif az < 260:
            idx = 11
        elif az < 280:
            idx = 12
        elif az < 310:
            idx = 13
        elif az < 320:
            idx = 14
        else:
            idx = 15

        return self._COMPASS_ES[idx] if language == "es-US" else self._COMPASS_EN[idx]

    def location(self, distKm, azText, city, country, language):
        if language == "es-US":
            return f"{distKm} km al {azText} de {city}, {country}"
        return f"{distKm} km {azText} of {city}, {country}"

    def region(self, lat, lon):
        # Only English
        return self.findRegion(lat, lon)

    def csvFile2dic(self, filename):
        """Load cities CSV into a list of dicts with precomputed floats and radians."""
        with open(filename, encoding="utf-8") as f:
            file_data = csv.reader(f)
            headers = next(file_data)
            places = []
            for row in file_data:
                if not row:
                    continue
                entry = dict(zip(headers, row))
                try:
                    lat_deg = float(entry["lat"])
                    lon_deg = float(entry["lon"])
                    lat_rad = radians(lat_deg)
                    lon_rad = radians(lon_deg)
                    entry["_lat_deg"] = lat_deg
                    entry["_lon_deg"] = lon_deg
                    entry["_lat_rad"] = lat_rad
                    entry["_lon_rad"] = lon_rad
                    entry["_cos_lat"] = cos(lat_rad)
                except (KeyError, ValueError):
                    pass
                places.append(entry)
            return places
