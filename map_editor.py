import io
import re
from contextlib import closing
import sqlite3
import threading
import time
from email.utils import parsedate_to_datetime
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import geopandas as gpd
import pandas as pd
import requests
from shapely.geometry import Polygon
from tkintermapview import TkinterMapView


class CachedTkinterMapView(TkinterMapView):
    """Map widget with policy-friendly on-demand tile caching."""

    def __init__(self, *args, cache_path, **kwargs):
        self.cache_path = str(cache_path)
        self.cache_lock = threading.Lock()
        with closing(sqlite3.connect(self.cache_path)) as connection:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS tile_cache "
                    "(url TEXT PRIMARY KEY, image BLOB NOT NULL, expires REAL NOT NULL, "
                    "etag TEXT, last_modified TEXT)"
                )
        super().__init__(*args, **kwargs)

    def pre_cache(self):
        # Only request tiles needed for the visible map; do not bulk-prefetch areas.
        while getattr(self, "running", False):
            time.sleep(0.25)

    @staticmethod
    def _expiry(headers, now):
        cache_control = headers.get("Cache-Control", "")
        match = re.search(r"(?:^|,)\s*max-age\s*=\s*(\d+)", cache_control, re.I)
        if match:
            return now + int(match.group(1))
        expires = headers.get("Expires")
        if expires:
            try:
                return parsedate_to_datetime(expires).timestamp()
            except (TypeError, ValueError, OverflowError):
                pass
        # OSM's tile policy specifies a seven-day minimum when cache headers
        # cannot be interpreted.
        return now + 7 * 24 * 60 * 60

    def request_image_from_server(self, tile_server, zoom, x, y):
        url = tile_server.replace("{x}", str(x)).replace("{y}", str(y)).replace("{z}", str(zoom))
        now = time.time()
        with self.cache_lock:
            with closing(sqlite3.connect(self.cache_path)) as connection:
                with connection:
                    row = connection.execute(
                        "SELECT image, expires, etag, last_modified FROM tile_cache WHERE url=?",
                        (url,),
                    ).fetchone()

        if row and row[1] > now:
            return io.BytesIO(row[0])

        headers = {"User-Agent": self.user_agent}
        if row and row[2]:
            headers["If-None-Match"] = row[2]
        if row and row[3]:
            headers["If-Modified-Since"] = row[3]

        try:
            response = requests.get(url, headers=headers, timeout=20)
            if response.status_code == 304 and row:
                expiry = self._expiry(response.headers, now)
                with self.cache_lock:
                    with closing(sqlite3.connect(self.cache_path)) as connection:
                        with connection:
                            connection.execute(
                                "UPDATE tile_cache SET expires=? WHERE url=?",
                                (expiry, url),
                            )
                return io.BytesIO(row[0])

            response.raise_for_status()
            image_data = response.content
            expiry = self._expiry(response.headers, now)
            with self.cache_lock:
                with closing(sqlite3.connect(self.cache_path)) as connection:
                    with connection:
                        connection.execute(
                            "INSERT OR REPLACE INTO tile_cache "
                            "(url, image, expires, etag, last_modified) VALUES (?, ?, ?, ?, ?)",
                            (url, image_data, expiry, response.headers.get("ETag"),
                             response.headers.get("Last-Modified")),
                        )
            return io.BytesIO(image_data)
        except Exception:
            if row:
                return io.BytesIO(row[0])
            raise


class MapEditor:
    """Simple map editor for adding polygon features to a loaded GIS layer."""

    ROAD_TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    AERIAL_TILES = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"

    def __init__(self, parent, source_gdf, source_path=None, output_base=""):
        if source_gdf is None or source_gdf.empty:
            messagebox.showwarning("No data", "Load a GIS layer before opening the Map Editor.")
            return
        if source_gdf.crs is None:
            messagebox.showerror(
                "Missing coordinate system",
                "The selected layer has no coordinate system. The map editor needs a known CRS to place it accurately.",
            )
            return

        self.source_path = source_path
        self.output_base = output_base
        self.geometry_name = source_gdf.geometry.name
        try:
            self.gdf = source_gdf.to_crs("EPSG:4326").copy()
        except Exception as exc:
            messagebox.showerror("Could not prepare map", str(exc))
            return

        self.window = tk.Toplevel(parent)
        self.window.title("GIS Map Editor")
        self.window.geometry("1180x780")
        self.window.minsize(800, 560)

        self.drawing = False
        self.draw_points = []
        self.preview_path = None
        self.preview_markers = []
        self.feature_polygons = []
        self.feature_paths = []
        self.feature_markers = []

        toolbar = ttk.Frame(self.window, padding=(8, 8, 8, 4))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="Road map", command=self.show_roads).pack(side="left")
        ttk.Button(toolbar, text="Aerial", command=self.show_aerial).pack(side="left", padx=(5, 12))
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Button(toolbar, text="Draw polygon", command=self.start_drawing).pack(side="left")
        ttk.Button(toolbar, text="Finish polygon", command=self.finish_drawing).pack(side="left", padx=5)
        ttk.Button(toolbar, text="Undo point", command=self.undo_point).pack(side="left")
        ttk.Button(toolbar, text="Cancel", command=self.cancel_drawing).pack(side="left", padx=5)
        ttk.Button(toolbar, text="Save updated GeoJSON…", command=self.save_geojson).pack(side="right")

        self.status_var = tk.StringVar(value="Ready. Choose Draw polygon, then click around the map.")
        ttk.Label(self.window, textvariable=self.status_var, padding=(9, 3)).pack(fill="x")

        cache_dir = Path.home() / "AppData" / "Local" / "GIStoSVG"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            cache_dir = Path.home() / ".gis_to_svg"
            cache_dir.mkdir(parents=True, exist_ok=True)
        self.map_widget = CachedTkinterMapView(
            self.window,
            width=1100,
            height=650,
            corner_radius=0,
            cache_path=cache_dir / "map_tiles.sqlite3",
            user_agent="GIS-to-SVG-Converter/1.0",
        )
        self.map_widget.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.map_widget.set_tile_server(self.ROAD_TILES, max_zoom=19)
        self.map_widget.add_left_click_map_command(self.map_clicked)

        self.attribution = ttk.Label(self.window, text="© OpenStreetMap contributors", anchor="e")
        self.attribution.place(relx=1.0, rely=1.0, anchor="se", x=-18, y=-15)

        self.draw_existing_features()
        self.zoom_to_data()

    def show_roads(self):
        self.map_widget.set_tile_server(self.ROAD_TILES, max_zoom=19)
        self.attribution.config(text="© OpenStreetMap contributors")
        self.status_var.set("Road map selected.")

    def show_aerial(self):
        self.map_widget.set_tile_server(self.AERIAL_TILES, max_zoom=19)
        self.attribution.config(
            text="Sources: Esri, Vantor, Earthstar Geographics, and the GIS User Community"
        )
        self.status_var.set("Aerial imagery selected. Imagery availability and detail vary by location.")

    def zoom_to_data(self):
        try:
            minx, miny, maxx, maxy = self.gdf.total_bounds
            if minx == maxx and miny == maxy:
                self.map_widget.set_position(float(miny), float(minx))
                self.map_widget.set_zoom(16)
            else:
                self.map_widget.fit_bounding_box((float(maxy), float(minx)), (float(miny), float(maxx)))
        except Exception:
            self.map_widget.set_position(51.5, -0.1)
            self.map_widget.set_zoom(6)

    def _add_polygon(self, geom):
        coords = [(float(y), float(x)) for x, y in geom.exterior.coords]
        if len(coords) >= 3:
            self.feature_polygons.append(
                self.map_widget.set_polygon(
                    coords,
                    fill_color="#3388ff",
                    outline_color="#174a80",
                    border_width=2,
                )
            )

    def draw_existing_features(self):
        for _, row in self.gdf.iterrows():
            geom = row[self.geometry_name]
            if geom is None or geom.is_empty:
                continue
            if geom.geom_type == "Polygon":
                self._add_polygon(geom)
            elif geom.geom_type == "MultiPolygon":
                for part in geom.geoms:
                    self._add_polygon(part)
            elif geom.geom_type in ("LineString", "LinearRing"):
                coords = [(float(y), float(x)) for x, y in geom.coords]
                if len(coords) >= 2:
                    self.feature_paths.append(self.map_widget.set_path(coords, color="#174a80", width=3))
            elif geom.geom_type == "MultiLineString":
                for part in geom.geoms:
                    coords = [(float(y), float(x)) for x, y in part.coords]
                    if len(coords) >= 2:
                        self.feature_paths.append(self.map_widget.set_path(coords, color="#174a80", width=3))
            elif geom.geom_type == "Point":
                self.feature_markers.append(self.map_widget.set_marker(float(geom.y), float(geom.x)))
            elif geom.geom_type == "MultiPoint":
                for part in geom.geoms:
                    self.feature_markers.append(self.map_widget.set_marker(float(part.y), float(part.x)))

    def start_drawing(self):
        self.cancel_drawing()
        self.drawing = True
        self.status_var.set("Drawing: click at each corner of the new polygon, then choose Finish polygon.")

    def map_clicked(self, coordinates):
        if not self.drawing:
            return
        lat, lon = coordinates
        self.draw_points.append((float(lat), float(lon)))
        self._refresh_preview()
        self.status_var.set(
            f"Drawing polygon: {len(self.draw_points)} point(s). Add more corners or choose Finish polygon."
        )

    def _refresh_preview(self):
        if self.preview_path is not None:
            self.preview_path.delete()
            self.preview_path = None
        for marker in self.preview_markers:
            marker.delete()
        self.preview_markers = []
        if len(self.draw_points) >= 2:
            self.preview_path = self.map_widget.set_path(self.draw_points, color="#e34a33", width=3)
        for lat, lon in self.draw_points:
            self.preview_markers.append(
                self.map_widget.set_marker(lat, lon, marker_color_circle="#e34a33", marker_color_outside="#ffffff")
            )

    def undo_point(self):
        if self.draw_points:
            self.draw_points.pop()
            self._refresh_preview()
            self.status_var.set(f"Drawing polygon: {len(self.draw_points)} point(s).")

    def cancel_drawing(self):
        self.drawing = False
        self.draw_points = []
        if self.preview_path is not None:
            self.preview_path.delete()
            self.preview_path = None
        for marker in self.preview_markers:
            marker.delete()
        self.preview_markers = []

    def finish_drawing(self):
        if not self.drawing:
            self.status_var.set("Choose Draw polygon before adding points.")
            return
        if len(self.draw_points) < 3:
            messagebox.showwarning("Not enough points", "A polygon needs at least three points.")
            return
        polygon = Polygon([(lon, lat) for lat, lon in self.draw_points])
        if not polygon.is_valid:
            messagebox.showwarning(
                "Polygon needs checking",
                "The boundary crosses over itself or is otherwise invalid. Undo a point or cancel and draw it again.",
            )
            return
        self.cancel_drawing()
        self.open_attribute_form(polygon)

    def open_attribute_form(self, polygon):
        dialog = tk.Toplevel(self.window)
        dialog.title("Enter new shape attributes")
        dialog.geometry("540x620")
        dialog.transient(self.window)
        dialog.grab_set()

        ttk.Label(
            dialog,
            text="Enter the details for this new polygon. The existing layer fields are shown below.",
            wraplength=500,
        ).pack(anchor="w", padx=12, pady=10)

        outer = ttk.Frame(dialog)
        outer.pack(fill="both", expand=True, padx=12, pady=4)
        canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        fields_frame = ttk.Frame(canvas)
        fields_frame.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=fields_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        variables = {}
        attribute_columns = [c for c in self.gdf.columns if c != self.geometry_name]
        for index, column in enumerate(attribute_columns):
            ttk.Label(fields_frame, text=str(column)).grid(row=index, column=0, sticky="w", padx=(0, 10), pady=4)
            variable = tk.StringVar()
            ttk.Entry(fields_frame, textvariable=variable, width=38).grid(row=index, column=1, sticky="ew", pady=4)
            variables[column] = variable
        fields_frame.columnconfigure(1, weight=1)

        def save_attributes():
            row = {column: None for column in attribute_columns}
            try:
                for column, variable in variables.items():
                    raw = variable.get().strip()
                    if not raw:
                        value = None
                    else:
                        dtype = self.gdf[column].dtype
                        if pd.api.types.is_integer_dtype(dtype):
                            value = int(raw)
                        elif pd.api.types.is_float_dtype(dtype):
                            value = float(raw)
                        elif pd.api.types.is_bool_dtype(dtype):
                            value = raw.casefold() in {"true", "1", "yes", "y"}
                        else:
                            value = raw
                    row[column] = value
                row[self.geometry_name] = polygon
                new_row = gpd.GeoDataFrame([row], geometry=self.geometry_name, crs="EPSG:4326")
                self.gdf = gpd.GeoDataFrame(
                    pd.concat([self.gdf, new_row], ignore_index=True),
                    geometry=self.geometry_name,
                    crs="EPSG:4326",
                )
                self._add_polygon(polygon)
                dialog.destroy()
                self.status_var.set(f"New polygon added. Layer now contains {len(self.gdf):,} features. Save to a new GeoJSON file.")
            except Exception as exc:
                messagebox.showerror("Could not add polygon", f"Please check the values you entered.\n\n{exc}", parent=dialog)

        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Add polygon", command=save_attributes).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=8)

    def save_geojson(self):
        suggested = Path(self.output_base).name if self.output_base else "updated_layer"
        if suggested.lower().endswith((".geojson", ".json", ".svg")):
            suggested = Path(suggested).stem
        initial_file = f"{suggested}_edited.geojson"
        initial_dir = str(Path(self.output_base).parent) if self.output_base and Path(self.output_base).parent.exists() else None
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title="Save updated layer as a new GeoJSON file",
            initialdir=initial_dir,
            initialfile=initial_file,
            defaultextension=".geojson",
            filetypes=[("GeoJSON files", "*.geojson"), ("All files", "*.*")],
        )
        if not path:
            return
        if not path.lower().endswith(".geojson"):
            path += ".geojson"
        try:
            self.gdf.to_file(path, driver="GeoJSON", index=False)
            self.status_var.set(f"Saved {len(self.gdf):,} features to {path}")
            messagebox.showinfo(
                "Updated GeoJSON saved",
                f"Your updated layer has been saved to:\n{path}\n\nFeatures: {len(self.gdf):,}\nCoordinate system: WGS84 (EPSG:4326).\n\nYour original file has not been changed.",
                parent=self.window,
            )
        except Exception as exc:
            messagebox.showerror("Could not save GeoJSON", str(exc), parent=self.window)
