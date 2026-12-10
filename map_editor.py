import io
import json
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
        self.window.minsize(800, 560)
        self.settings_path = Path.home() / "AppData" / "Local" / "GIStoSVG" / "map_editor_window.json"
        if not self.settings_path.parent.exists():
            self.settings_path = Path.home() / ".gis_to_svg" / "map_editor_window.json"
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            self.window.geometry(saved.get("geometry", "1180x780"))
            if saved.get("maximized", True):
                self.window.state("zoomed")
        except Exception:
            self.window.geometry("1180x780")
            try:
                self.window.state("zoomed")
            except tk.TclError:
                pass
        self.window.protocol("WM_DELETE_WINDOW", self.close_window)

        self.drawing = False
        self.draw_points = []
        self.preview_path = None
        self.preview_markers = []
        self.feature_polygons = []
        self.feature_paths = []
        self.feature_markers = []
        self.selected_index = None
        self.vertex_markers = []
        self.editing_vertices = False
        self.curve_markers = []
        self.curve_base_coords = []
        self.editing_curves = False

        toolbar = ttk.Frame(self.window, padding=(8, 8, 8, 4))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="Road map", command=self.show_roads).pack(side="left")
        ttk.Button(toolbar, text="Aerial", command=self.show_aerial).pack(side="left", padx=(5, 12))
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=5)
        ttk.Button(toolbar, text="Draw polygon", command=self.start_drawing).pack(side="left")
        ttk.Button(toolbar, text="Finish polygon", command=self.finish_drawing).pack(side="left", padx=5)
        ttk.Button(toolbar, text="Undo point", command=self.undo_point).pack(side="left")
        ttk.Button(toolbar, text="Cancel", command=self.cancel_drawing).pack(side="left", padx=5)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Button(toolbar, text="Edit points", command=self.toggle_vertex_edit).pack(side="left")
        ttk.Button(toolbar, text="Curve edge", command=self.toggle_curve_edit).pack(side="left", padx=4)
        ttk.Button(toolbar, text="Edit attributes", command=self.edit_selected_attributes).pack(side="left")
        ttk.Button(toolbar, text="Delete polygon", command=self.delete_selected).pack(side="left")
        ttk.Button(toolbar, text="Save updated GeoJSON…", command=self.save_geojson).pack(side="right")

        self.mode_var = tk.StringVar(value="READY  |  Select a polygon or choose a tool")
        self.mode_banner = ttk.Label(
            self.window, textvariable=self.mode_var, padding=(10, 7),
            foreground="#17324d", background="#e8eef5", font=("Segoe UI", 10, "bold")
        )
        self.mode_banner.pack(fill="x")
        self.status_var = tk.StringVar(value="Tip: select a polygon to see its editable corner points.")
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

        # Intercept canvas events so edit-handle drags are not treated as map pans.
        self._handle_items = {}
        self.active_drag_type = None
        self.active_vertex = None
        self.active_curve_edge = None
        self.map_widget.canvas.bind("<Button-1>", self._canvas_button_press)
        self.map_widget.canvas.bind("<B1-Motion>", self._canvas_mouse_move)
        self.map_widget.canvas.bind("<ButtonRelease-1>", self._canvas_button_release)

        self.attribution = ttk.Label(self.window, text="© OpenStreetMap contributors", anchor="e")
        self.attribution.place(relx=1.0, rely=1.0, anchor="se", x=-18, y=-15)

        self.draw_existing_features()
        self.zoom_to_data()

    def show_roads(self):
        self.map_widget.set_tile_server(self.ROAD_TILES, max_zoom=19)
        self.attribution.config(text="© OpenStreetMap contributors")
        self.mode_var.set("READY  |  Select a polygon or choose a tool")
        self.status_var.set("Road map selected.")

    def show_aerial(self):
        self.map_widget.set_tile_server(self.AERIAL_TILES, max_zoom=19)
        self.attribution.config(
            text="Sources: Esri, Vantor, Earthstar Geographics, and the GIS User Community"
        )
        self.mode_var.set("READY  |  Select a polygon or choose a tool")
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

    def _add_polygon(self, geom, feature_index=None):
        coords = [(float(y), float(x)) for x, y in geom.exterior.coords]
        if len(coords) >= 3:
            shape = self.map_widget.set_polygon(
                coords,
                fill_color="#b9dff5",
                outline_color="#315b78",
                border_width=2,
                command=lambda _shape, idx=feature_index: self.select_feature(idx),
            )
            shape.feature_index = feature_index
            self.feature_polygons.append(shape)

    def close_window(self):
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(json.dumps({
                "geometry": self.window.geometry(),
                "maximized": self.window.state() == "zoomed",
            }), encoding="utf-8")
        except Exception:
            pass
        self.window.destroy()

    def select_feature(self, feature_index):
        if feature_index is None or feature_index not in self.gdf.index:
            return
        self.selected_index = feature_index
        for shape in self.feature_polygons:
            selected = getattr(shape, "feature_index", None) == feature_index
            shape.outline_color = "#006f6b" if selected else "#315b78"
            shape.fill_color = "#009e99" if selected else "#b9dff5"
            shape.border_width = 4 if selected else 2
            shape.draw()
            if getattr(shape, "canvas_polygon", None):
                self.map_widget.canvas.itemconfigure(
                    shape.canvas_polygon,
                    fill=shape.fill_color,
                    outline=shape.outline_color,
                    width=shape.border_width,
                    stipple="" if selected else "gray25",
                )
        self._clear_vertex_markers()
        self._clear_curve_markers()
        self.editing_vertices = True
        self.editing_curves = False
        self._show_vertex_markers()
        self.mode_var.set("SELECTED  |  Yellow points are editable corners — drag a point to move it")
        self.status_var.set(f"Selected feature {feature_index}. Choose Edit points, Curve edge, Edit attributes or Delete polygon.")

    def _redraw_features(self):
        self._clear_vertex_markers()
        self._clear_curve_markers()
        for obj in self.feature_polygons + self.feature_paths + self.feature_markers:
            try:
                obj.delete()
            except Exception:
                pass
        self.feature_polygons, self.feature_paths, self.feature_markers = [], [], []
        self.draw_existing_features()

    def delete_selected(self):
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            messagebox.showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        if not messagebox.askyesno("Delete polygon", "Delete this feature from the working copy?"):
            return
        self.gdf = self.gdf.drop(index=self.selected_index).reset_index(drop=True)
        self.selected_index = None
        self._redraw_features()
        self.mode_var.set("READY  |  Select a polygon or choose a tool")
        self.status_var.set("Feature deleted from the working copy. Save to keep the change.")

    def edit_selected_attributes(self):
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            messagebox.showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.open_attribute_form(self.gdf.loc[self.selected_index, self.geometry_name], self.selected_index)

    def toggle_vertex_edit(self):
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            messagebox.showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.editing_vertices = not self.editing_vertices
        self.editing_curves = False
        self._clear_vertex_markers()
        self._clear_curve_markers()
        if self.editing_vertices:
            self._show_vertex_markers()
            self.mode_var.set("MOVE POINTS  |  Yellow handles are polygon corners — drag to move")
            self.status_var.set("Drag a yellow corner handle. The map will not pan while you drag a handle.")
        else:
            self.mode_var.set("SELECTED  |  Polygon selected")
            self.status_var.set("Point editing finished.")

    def toggle_curve_edit(self):
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            messagebox.showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.editing_curves = not self.editing_curves
        self._clear_curve_markers()
        if self.editing_curves:
            self.editing_vertices = False
            self._clear_vertex_markers()
            self._show_curve_handles()
            self.mode_var.set("CURVE EDIT  |  Purple handles reshape an edge — drag one and release")
            self.status_var.set("Drag a purple edge handle to reshape that boundary. Release to finish.")
        else:
            self.mode_var.set("SELECTED  |  Polygon selected")
            self.status_var.set("Curve editing finished.")

    def _unregister_handle_items(self, marker):
        for item in (getattr(marker, "polygon", None), getattr(marker, "big_circle", None)):
            if item:
                self._handle_items.pop(item, None)

    def _clear_curve_markers(self):
        for marker in self.curve_markers:
            self._unregister_handle_items(marker)
            try:
                marker.delete()
            except Exception:
                pass
        self.curve_markers = []

    def _show_curve_handles(self):
        geom = self.gdf.loc[self.selected_index, self.geometry_name]
        if geom is None or geom.geom_type != "Polygon":
            self.status_var.set("Curve editing currently supports single Polygon features.")
            return
        coords = list(geom.exterior.coords)[:-1]
        self.curve_base_coords = list(coords)
        for i, start in enumerate(coords):
            end = coords[(i + 1) % len(coords)]
            marker = self.map_widget.set_marker(
                (start[1] + end[1]) / 2, (start[0] + end[0]) / 2,
                marker_color_circle="#8b5cf6", marker_color_outside="#ffffff",
            )
            self.curve_markers.append(marker)
            self._register_handle_items(marker, "curve", i)

    def _begin_curve_drag(self, edge_index, _event=None):
        self.mode_var.set("RESHAPING EDGE  |  Drag the purple handle; release to finish")
        return "break"

    def _drag_curve_handle(self, edge_index, event):
        if not self.editing_curves or self.selected_index is None:
            return
        try:
            control_lat, control_lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
            coords = list(self.curve_base_coords)
            start, end = coords[edge_index], coords[(edge_index + 1) % len(coords)]
            curve = []
            for step in range(13):
                t = step / 12
                u = 1 - t
                curve.append((u*u*start[0] + 2*u*t*control_lon + t*t*end[0],
                              u*u*start[1] + 2*u*t*control_lat + t*t*end[1]))
            updated_coords = coords[:edge_index] + curve + coords[edge_index + 2:]
            if edge_index == len(coords) - 1:
                updated_coords = coords[:-1] + curve
            updated = Polygon(updated_coords)
            if updated.is_valid:
                self.gdf.at[self.selected_index, self.geometry_name] = updated
                for shape in self.feature_polygons:
                    if getattr(shape, "feature_index", None) == self.selected_index:
                        shape.position_list = [(lat, lon) for lon, lat in updated.exterior.coords]
                        shape.draw()
                marker = self.curve_markers[edge_index]
                self._unregister_handle_items(marker)
                marker.set_position(float(control_lat), float(control_lon))
                self._register_handle_items(marker, "curve", edge_index)
                self.status_var.set("Curved boundary updated. Save to keep the change.")
            return "break"
        except Exception:
            return "break"

    def _finish_curve_drag(self, _event=None):
        if self.selected_index is not None and self.selected_index in self.gdf.index:
            geom = self.gdf.loc[self.selected_index, self.geometry_name]
            if geom is not None and geom.geom_type == "Polygon":
                self.curve_base_coords = list(geom.exterior.coords)[:-1]
                self._clear_curve_markers()
                if self.editing_curves:
                    self._show_curve_handles()
        return "break"

    def _clear_vertex_markers(self):
        for marker in self.vertex_markers:
            self._unregister_handle_items(marker)
            try:
                marker.delete()
            except Exception:
                pass
        self.vertex_markers = []

    def _show_vertex_markers(self):
        geom = self.gdf.loc[self.selected_index, self.geometry_name]
        if geom is None or geom.geom_type != "Polygon":
            self.status_var.set("Point editing currently supports single Polygon features.")
            return
        for i, (lon, lat) in enumerate(list(geom.exterior.coords)[:-1]):
            marker = self.map_widget.set_marker(
                float(lat), float(lon),
                marker_color_circle="#facc15",
                marker_color_outside="#263238",
            )
            self.vertex_markers.append(marker)
            self._register_handle_items(marker, "vertex", i)

    def _register_handle_items(self, marker, handle_type, index):
        # Register both visible canvas shapes belonging to a map marker.
        for item in (getattr(marker, "polygon", None), getattr(marker, "big_circle", None)):
            if item:
                self._handle_items[item] = (handle_type, index)

    def _find_handle_at(self, x, y):
        # A forgiving hit area makes the small handles easier to grab.
        for item in reversed(self.map_widget.canvas.find_overlapping(x - 10, y - 10, x + 10, y + 10)):
            if item in self._handle_items:
                return self._handle_items[item]
        return None

    def _canvas_button_press(self, event):
        handle = self._find_handle_at(event.x, event.y)
        if handle is None:
            return self.map_widget.mouse_click(event)
        self.active_drag_type, index = handle
        self.map_widget.fading_possible = False
        if self.active_drag_type == "vertex":
            self.active_vertex = index
            self._begin_vertex_drag(index, event)
        else:
            self.active_curve_edge = index
            self._begin_curve_drag(index, event)
        return "break"

    def _canvas_mouse_move(self, event):
        if self.active_drag_type == "vertex" and self.active_vertex is not None:
            self._drag_vertex(self.active_vertex, event)
            return "break"
        if self.active_drag_type == "curve" and self.active_curve_edge is not None:
            self._drag_curve_handle(self.active_curve_edge, event)
            return "break"
        return self.map_widget.mouse_move(event)

    def _canvas_button_release(self, event):
        if self.active_drag_type is not None:
            if self.active_drag_type == "vertex":
                self._finish_vertex_drag(event)
            else:
                self._finish_curve_drag(event)
            self.active_drag_type = None
            self.active_vertex = None
            self.active_curve_edge = None
            self.map_widget.fading_possible = True
            return "break"
        return self.map_widget.mouse_release(event)

    def _begin_vertex_drag(self, vertex_index, _event=None):
        self.active_vertex = vertex_index
        self.mode_var.set("MOVING POINT  |  Drag the yellow handle; release to finish")
        return "break"

    def _finish_vertex_drag(self, _event=None):
        self.active_vertex = None
        if self.selected_index is not None:
            self.mode_var.set("SELECTED  |  Yellow points are editable corners — drag a point to move it")
        return "break"

    def _drag_vertex(self, vertex_index, event):
        if not self.editing_vertices or self.selected_index is None:
            return
        try:
            lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
            geom = self.gdf.loc[self.selected_index, self.geometry_name]
            coords = list(geom.exterior.coords)[:-1]
            coords[vertex_index] = (float(lon), float(lat))
            updated = Polygon(coords)
            if updated.is_valid:
                self.gdf.at[self.selected_index, self.geometry_name] = updated
                marker = self.vertex_markers[vertex_index]
                self._unregister_handle_items(marker)
                marker.set_position(float(lat), float(lon))
                self._register_handle_items(marker, "vertex", vertex_index)
                for shape in self.feature_polygons:
                    if getattr(shape, "feature_index", None) == self.selected_index:
                        shape.position_list = [(y, x) for x, y in updated.exterior.coords]
                        shape.draw()
                self.status_var.set("Boundary point moved. Save to keep the change.")
            return "break"
        except Exception:
            return "break"

    def draw_existing_features(self):
        for feature_index, row in self.gdf.iterrows():
            geom = row[self.geometry_name]
            if geom is None or geom.is_empty:
                continue
            if geom.geom_type == "Polygon":
                self._add_polygon(geom, feature_index)
            elif geom.geom_type == "MultiPolygon":
                for part in geom.geoms:
                    self._add_polygon(part, feature_index)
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
        self.mode_var.set("DRAWING  |  Click boundary points; click the first point again to close")
        self.status_var.set("Click around the boundary. The first point is marked; click it again to finish.")

    def map_clicked(self, coordinates):
        if not self.drawing:
            return
        lat, lon = float(coordinates[0]), float(coordinates[1])
        if len(self.draw_points) >= 3:
            first_lat, first_lon = self.draw_points[0]
            if ((lat - first_lat) ** 2 + (lon - first_lon) ** 2) ** 0.5 < 0.00012:
                self.finish_drawing()
                return
        self.draw_points.append((lat, lon))
        self._refresh_preview()
        self.status_var.set(
            f"Drawing polygon: {len(self.draw_points)} point(s). Click the first point again to finish."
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
        self.mode_var.set("NEW POLYGON  |  Enter its attributes")
        self.open_attribute_form(polygon)

    def open_attribute_form(self, polygon, feature_index=None):
        editing_existing = feature_index is not None
        dialog = tk.Toplevel(self.window)
        dialog.title("Edit polygon attributes" if editing_existing else "Enter new shape attributes")
        dialog.geometry("540x620")
        dialog.transient(self.window)
        dialog.grab_set()

        ttk.Label(
            dialog,
            text=("Update the details for this polygon." if editing_existing else
                  "Enter the details for this new polygon. The existing layer fields are shown below."),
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
            current = self.gdf.loc[feature_index, column] if editing_existing else ""
            variable = tk.StringVar(value="" if pd.isna(current) else str(current))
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
                if editing_existing:
                    for column, value in row.items():
                        self.gdf.at[feature_index, column] = value
                    self.gdf.at[feature_index, self.geometry_name] = polygon
                    self._redraw_features()
                    self.select_feature(feature_index)
                else:
                    new_row = gpd.GeoDataFrame([row], geometry=self.geometry_name, crs="EPSG:4326")
                    self.gdf = gpd.GeoDataFrame(
                        pd.concat([self.gdf, new_row], ignore_index=True),
                        geometry=self.geometry_name,
                        crs="EPSG:4326",
                    )
                    self._redraw_features()
                    self.select_feature(self.gdf.index[-1])
                    self.mode_var.set("NEW POLYGON ADDED  |  Polygon remains visible on the map")
                dialog.destroy()
                self.status_var.set(
                    f"Polygon {'updated' if editing_existing else 'added'}. Layer contains {len(self.gdf):,} features. Save to a new GeoJSON file."
                )
            except Exception as exc:
                messagebox.showerror("Could not add polygon", f"Please check the values you entered.\n\n{exc}", parent=dialog)

        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Save changes" if editing_existing else "Add polygon", command=save_attributes).pack(side="right")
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
