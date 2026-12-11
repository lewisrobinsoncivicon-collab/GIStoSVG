import io
import base64
import sys
import json
import re
import html
import xml.etree.ElementTree as ET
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
from shapely.geometry import LineString, Point, Polygon, MultiPolygon
from shapely import wkt as shapely_wkt
from shapely.affinity import translate
from shapely.ops import nearest_points
from tkintermapview import TkinterMapView
from tkintermapview.utility_functions import decimal_to_osm
from PIL import ImageGrab, Image, ImageTk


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
        # Keep vector drawing zoomable beyond the source imagery's native detail.
        native_zoom = min(int(zoom), int(getattr(self, "native_max_zoom", 19)))
        scale = 2 ** max(0, int(zoom) - native_zoom)
        parent_x, parent_y = x // scale, y // scale
        url = tile_server.replace("{x}", str(x)).replace("{y}", str(y)).replace("{z}", str(zoom))
        request_url = tile_server.replace("{x}", str(parent_x)).replace("{y}", str(parent_y)).replace("{z}", str(native_zoom))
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
            response = requests.get(request_url, headers=headers, timeout=20)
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
            image = Image.open(io.BytesIO(response.content)).convert("RGB")
            if scale > 1:
                tile_size = 256
                offset_x = (x % scale) * tile_size // scale
                offset_y = (y % scale) * tile_size // scale
                crop_size = max(1, tile_size // scale)
                image = image.crop((offset_x, offset_y, offset_x + crop_size, offset_y + crop_size))
                image = image.resize((tile_size, tile_size), Image.Resampling.BILINEAR)
            output = io.BytesIO()
            image.save(output, format="PNG")
            image_data = output.getvalue()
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

    BASEMAPS = {
        "Road": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                 "© OpenStreetMap contributors", 19),
        "Aerial": ("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
                  "Sources: Esri, Vantor, Earthstar Geographics, and the GIS User Community", 19),
        "Topographic": ("https://a.tile.opentopomap.org/{z}/{x}/{y}.png",
                        "Map data: © OpenStreetMap contributors, SRTM | Map style: © OpenTopoMap (CC-BY-SA)", 17),
        "Humanitarian": ("https://tile.openstreetmap.fr/hot/{z}/{x}/{y}.png",
                         "© OpenStreetMap contributors, Tiles style by Humanitarian OpenStreetMap Team", 19),
        "Terrain relief": ("https://server.arcgisonline.com/ArcGIS/rest/services/Elevation/World_Hillshade/MapServer/tile/{z}/{y}/{x}",
                           "Sources: Esri, Vantor, Airbus DS, USGS, NGA, NASA, CGIAR, N Robinson, NCEAS, NLS, OS, NMA, Geodatastyrelsen, Rijkswaterstaat, GSA, Geoland, FEMA, Intermap, and the GIS user community", 16),
    }

    def __init__(self, parent, source_gdf, source_path=None, output_base=""):
        self.source_path = source_path
        self.output_base = output_base
        self.geometry_name = source_gdf.geometry.name if source_gdf is not None and hasattr(source_gdf, "geometry") else "geometry"
        try:
            if source_gdf is None:
                self.gdf = gpd.GeoDataFrame(
                    {"Location Code": pd.Series(dtype="object")},
                    geometry=gpd.GeoSeries([], crs="EPSG:4326"),
                    crs="EPSG:4326",
                )
            elif source_gdf.crs is None:
                self._showerror("Missing coordinate system", "This layer has no coordinate system. Assign its correct CRS before editing.")
                return
            else:
                self.gdf = source_gdf.to_crs("EPSG:4326").copy()
            if "Location Code" not in self.gdf.columns:
                self.gdf["Location Code"] = None
        except Exception as exc:
            self._showerror("Could not prepare map", str(exc))
            return
        self.undo_stack = []
        self.action_mode = None
        self._move_start = None
        self._move_original = None
        self._vertex_preview = None

        self.window = tk.Toplevel(parent)
        self.window.transient(parent)
        self.window.title("GIS and SVG Tool")
        self.window.configure(bg="#f3f6f7")
        style = ttk.Style(self.window)
        style.configure("Toolbar.TLabel", background="#f3f6f7", foreground="#536975",
                        font=("Segoe UI", 8, "bold"))
        style.configure("Toolbar.TButton", padding=(10, 6), background="#ffffff", foreground="#183b4a", borderwidth=0, font=("Segoe UI", 9))
        style.map("Toolbar.TButton", background=[("active", "#edf2f3"), ("pressed", "#e1e9eb")])
        style.configure("Tool.TButton", padding=(10, 6), background="#ffffff", foreground="#183b4a", borderwidth=0, font=("Segoe UI", 9))
        style.map("Tool.TButton", background=[("active", "#edf2f3"), ("pressed", "#e1e9eb")])
        style.configure("ToolActive.TButton", padding=(10, 6), background="#008f89", foreground="#ffffff", borderwidth=0, font=("Segoe UI", 9))
        style.map("ToolActive.TButton", background=[("active", "#00716d")])
        style.configure("Accent.TButton", padding=(10, 6), background="#ffffff", foreground="#183b4a", borderwidth=0, font=("Segoe UI", 9))
        style.map("Accent.TButton", background=[("active", "#edf2f3"), ("pressed", "#e1e9eb")])
        self.window.lift()
        self.window.focus_force()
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
        self.vertex_handles = []
        self.editing_vertices = False
        self.curve_markers = []
        self.curve_handles = []
        self.curve_base_coords = []
        self.active_curve_part = None
        self.editing_curves = False

        brand = tk.Frame(self.window, bg="#ffffff", padx=18, pady=10,
                         highlightbackground="#d8e2e5", highlightthickness=1)
        brand.pack(fill="x")
        self._load_brand_logo(brand, height=42)
        tk.Label(brand, text="GIS and SVG Tool", bg="#ffffff", fg="#173746", font=("Segoe UI", 12, "bold")).pack(side="left", padx=18)
        self._load_civicon_app_icon(brand)

        toolbar = ttk.Frame(self.window, padding=(10, 8, 10, 3))
        toolbar.pack(fill="x")
        toolrow1 = ttk.Frame(toolbar)
        toolrow1.pack(fill="x", pady=(0, 4))
        ttk.Label(toolrow1, text="BACKGROUND", style="Toolbar.TLabel").pack(side="left", padx=(0, 7))
        self.basemap_var = tk.StringVar(value="Road")
        self.basemap_combo = ttk.Combobox(toolrow1, textvariable=self.basemap_var,
            values=list(self.BASEMAPS), state="readonly", width=15)
        self.basemap_combo.pack(side="left", padx=(0, 10))
        self.basemap_combo.bind("<<ComboboxSelected>>", lambda _e: self.set_basemap(self.basemap_var.get()))
        self.action_buttons = {}
        self._add_action_button(toolrow1, "draw", "Draw polygon", self.start_drawing)
        ttk.Button(toolrow1, text="Finish", command=self.finish_drawing, style="Tool.TButton").pack(side="left", padx=3)
        ttk.Button(toolrow1, text="Undo", command=self.undo, style="Tool.TButton").pack(side="left", padx=3)
        ttk.Button(toolrow1, text="Cancel", command=self.cancel_action, style="Tool.TButton").pack(side="left", padx=3)
        toolrow2 = ttk.Frame(toolbar)
        toolrow2.pack(fill="x", pady=(0, 3))
        self._add_action_button(toolrow2, "vertices", "Edit points", self.toggle_vertex_edit)
        self._add_action_button(toolrow2, "move", "Move polygon", self.start_move_polygon)
        self._add_action_button(toolrow2, "add_vertex", "Add point", self.start_add_vertex)
        toolrow3 = ttk.Frame(toolbar)
        toolrow3.pack(fill="x")
        self._add_action_button(toolrow3, "curve", "Curve edge", self.toggle_curve_edit)
        ttk.Button(toolrow3, text="Edit attributes", command=self.edit_selected_attributes, style="Tool.TButton").pack(side="left", padx=3)
        ttk.Button(toolrow3, text="Delete polygon", command=self.delete_selected, style="Tool.TButton").pack(side="left", padx=3)
        filebar = ttk.Frame(self.window, padding=(8, 2, 8, 5))
        filebar.pack(fill="x")
        filerow = ttk.Frame(filebar)
        filerow.pack(fill="x")
        ttk.Label(filerow, text="FILE").pack(side="left", padx=(0, 8))
        ttk.Button(filerow, text="Import SVG…", command=self.import_svg, style="Toolbar.TButton").pack(side="left", padx=3)
        ttk.Button(filerow, text="Save GeoJSON…", command=self.save_geojson, style="Toolbar.TButton").pack(side="left", padx=3)
        ttk.Button(filerow, text="Save SVG…", command=self.save_svg, style="Toolbar.TButton").pack(side="left", padx=3)
        ttk.Button(filerow, text="Save File Geodatabase…", command=self.save_gdb, style="Toolbar.TButton").pack(side="left", padx=3)
        self.include_background_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(filebar, text="Include current map background in SVG",
                        variable=self.include_background_var).pack(anchor="w", padx=(52, 4), pady=(2, 0))

        self.mode_var = tk.StringVar(value="READY  |  Select a polygon or choose a tool")
        self.mode_banner = ttk.Label(
            self.window, textvariable=self.mode_var, padding=(10, 7),
            foreground="#102b3a", background="#dff1ef", font=("Segoe UI", 10, "bold")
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
        self.map_widget.set_tile_server(self.BASEMAPS["Road"][0], max_zoom=22)
        self.map_widget.native_max_zoom = self.BASEMAPS["Road"][2]
        self.map_widget.add_left_click_map_command(self.map_clicked)

        # A first-priority bindtag intercepts edit gestures before TkinterMapView
        # can interpret them as map drags.
        self._handle_items = {}
        self.active_drag_type = None
        self.active_vertex = None
        self.active_curve_edge = None
        self._editor_click_claimed = False
        self._editor_bindtag = f"GIStoSVGEditor{id(self)}"
        canvas = self.map_widget.canvas
        canvas.bindtags((self._editor_bindtag, *canvas.bindtags()))
        canvas.bind_class(self._editor_bindtag, "<Button-1>", self._canvas_button_press)
        canvas.bind_class(self._editor_bindtag, "<B1-Motion>", self._canvas_mouse_move)
        canvas.bind_class(self._editor_bindtag, "<ButtonRelease-1>", self._canvas_button_release)
        canvas.bind_class(self._editor_bindtag, "<Motion>", self._canvas_hover)

        self.attribution = ttk.Label(self.window, text="© OpenStreetMap contributors", anchor="e")
        self.attribution.place(relx=1.0, rely=1.0, anchor="se", x=-18, y=-15)

        self.draw_existing_features()
        self.zoom_to_data()


    def _showinfo(self, *args, **kwargs):
        kwargs.setdefault("parent", getattr(self, "window", None))
        return messagebox.showinfo(*args, **kwargs)

    def _showwarning(self, *args, **kwargs):
        kwargs.setdefault("parent", getattr(self, "window", None))
        return messagebox.showwarning(*args, **kwargs)

    def _showerror(self, *args, **kwargs):
        kwargs.setdefault("parent", getattr(self, "window", None))
        return messagebox.showerror(*args, **kwargs)

    def _logo_source(self):
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        return Image.open(base / "assets" / "CiviconLogoTransparent.png").convert("RGBA")

    def _load_brand_logo(self, parent, height=42):
        try:
            image = self._logo_source()
            width = max(1, int(image.width * height / image.height))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            self.brand_logo = ImageTk.PhotoImage(image)
            tk.Label(parent, image=self.brand_logo, bg="#ffffff", bd=0).pack(side="left")
        except Exception:
            tk.Label(parent, text="CIVICON", bg="#ffffff", fg="#102b3a", font=("Segoe UI", 19, "bold")).pack(side="left")

    def _load_civicon_app_icon(self, parent):
        try:
            source = self._logo_source()
            side = min(source.height, source.width)
            mark = source.crop((0, 0, side, side)).resize((40, 40), Image.Resampling.LANCZOS)
            self.app_icon = ImageTk.PhotoImage(mark)
            tk.Label(parent, image=self.app_icon, bg="#ffffff", bd=0).pack(side="right")
            self.window.iconphoto(True, self.app_icon)
        except Exception:
            pass

    def set_basemap(self, name):
        tile_url, attribution, max_zoom = self.BASEMAPS[name]
        self.map_widget.set_tile_server(tile_url, max_zoom=22)
        self.map_widget.native_max_zoom = max_zoom
        self.attribution.config(text=attribution)
        self.status_var.set(f"{name} background selected.")
        self.mode_var.set("READY  |  Select a polygon or choose a tool")

    def show_roads(self):
        self.basemap_var.set("Road")
        self.set_basemap("Road")

    def show_aerial(self):
        self.basemap_var.set("Aerial")
        self.set_basemap("Aerial")


    def _add_action_button(self, toolbar, key, label, command):
        button = ttk.Button(toolbar, text=label, command=command, style="Tool.TButton")
        button.pack(side="left", padx=3)
        self.action_buttons[key] = button

    def _set_action(self, mode):
        self.action_mode = mode
        for key, button in self.action_buttons.items():
            button.configure(style="ToolActive.TButton" if key == mode else "Tool.TButton")

    def _push_undo(self, label):
        self.undo_stack.append((label, self.gdf.copy(deep=True)))
        if len(self.undo_stack) > 100:
            self.undo_stack.pop(0)

    def undo(self):
        if self.drawing and self.draw_points:
            self.undo_point()
            return
        if not self.undo_stack:
            self.status_var.set("There is nothing to undo yet.")
            return
        label, previous = self.undo_stack.pop()
        self.gdf = previous
        self.selected_index = None
        self.cancel_action()
        self._redraw_features()
        self.status_var.set(f"Undid: {label}.")

    def zoom_to_data(self):
        try:
            if self.gdf.empty:
                raise ValueError("No features")
            minx, miny, maxx, maxy = self.gdf.total_bounds
            if minx == maxx and miny == maxy:
                self.map_widget.set_position(float(miny), float(minx))
                self.map_widget.set_zoom(16)
            else:
                self.map_widget.fit_bounding_box((float(maxy), float(minx)), (float(miny), float(maxx)))
        except Exception:
            self.map_widget.set_position(51.4700, -0.4543)
            self.map_widget.set_zoom(13)

    def _add_polygon(self, geom, feature_index=None, part_index=0):
        coords = [(float(y), float(x)) for x, y in geom.exterior.coords]
        if len(coords) >= 3:
            shape = self.map_widget.set_polygon(
                coords, fill_color="#b9dff5", outline_color="#315b78",
                border_width=2,
            )
            shape.feature_index = feature_index
            shape.part_index = part_index
            # TkinterMapView's default hand cursor conflicts with the editor's
            # move cursor, so hover feedback is controlled by this editor.
            self.map_widget.canvas.tag_unbind(shape.canvas_polygon, "<Enter>")
            self.map_widget.canvas.tag_unbind(shape.canvas_polygon, "<Leave>")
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
        if feature_index == self.selected_index and self.action_mode == "add_vertex":
            return
        self.cancel_action(keep_selection=True)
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
        self._set_action("vertices")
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
            self._showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self._push_undo("delete polygon")
        self.gdf = self.gdf.drop(index=self.selected_index).reset_index(drop=True)
        self.selected_index = None
        self._redraw_features()
        self.mode_var.set("READY  |  Select a polygon or choose a tool")
        self.status_var.set("Feature deleted from the working copy. Save to keep the change.")

    def edit_selected_attributes(self):
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            self._showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.open_attribute_form(self.gdf.loc[self.selected_index, self.geometry_name], self.selected_index)

    def toggle_vertex_edit(self):
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            self._showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.editing_vertices = not self.editing_vertices
        self.editing_curves = False
        self._set_action("vertices" if self.editing_vertices else None)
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
        if self.action_mode == "curve":
            self.deselect_feature()
            return
        if self.selected_index is None or self.selected_index not in self.gdf.index:
            self._showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.editing_curves = not self.editing_curves
        self._clear_curve_markers()
        self._set_action("curve" if self.editing_curves else None)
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
        if geom is None or geom.geom_type not in ("Polygon", "MultiPolygon"):
            self.status_var.set("Curve editing is available for Polygon and MultiPolygon features.")
            return
        parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
        self.curve_handles = []
        for part_index, part in enumerate(parts):
            coords = list(part.exterior.coords)[:-1]
            for edge_index, start in enumerate(coords):
                end = coords[(edge_index + 1) % len(coords)]
                marker = self.map_widget.set_marker((start[1] + end[1]) / 2, (start[0] + end[0]) / 2,
                    marker_color_circle="#8b5cf6", marker_color_outside="#ffffff")
                handle_index = len(self.curve_markers)
                self.curve_markers.append(marker)
                self.curve_handles.append((part_index, edge_index))
                self._register_handle_items(marker, "curve", handle_index)

    def _begin_curve_drag(self, handle_index, _event=None):
        geom = self.gdf.loc[self.selected_index, self.geometry_name]
        parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
        part_index, _edge_index = self.curve_handles[handle_index]
        self.curve_base_coords = list(parts[part_index].exterior.coords)[:-1]
        self._push_undo("reshape polygon edge")
        self.mode_var.set("RESHAPING EDGE  |  Drag the purple handle; release to finish")
        return "break"

    def _drag_curve_handle(self, handle_index, event):
        if not self.editing_curves or self.selected_index is None:
            return "break"
        try:
            control_lat, control_lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
            part_index, edge_index = self.curve_handles[handle_index]
            coords = list(self.curve_base_coords)
            start, end = coords[edge_index], coords[(edge_index + 1) % len(coords)]
            curve_points = []
            for step in range(13):
                t = step / 12
                u = 1 - t
                curve_points.append((u*u*start[0] + 2*u*t*control_lon + t*t*end[0],
                                     u*u*start[1] + 2*u*t*control_lat + t*t*end[1]))
            updated_coords = coords[:edge_index] + curve_points + coords[edge_index + 2:]
            if edge_index == len(coords) - 1:
                updated_coords = coords[:-1] + curve_points
            updated_part = Polygon(updated_coords)
            if updated_part.is_valid:
                geom = self.gdf.loc[self.selected_index, self.geometry_name]
                parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
                parts[part_index] = updated_part
                updated = MultiPolygon(parts) if geom.geom_type == "MultiPolygon" else updated_part
                self.gdf.at[self.selected_index, self.geometry_name] = updated
                for shape in self.feature_polygons:
                    if getattr(shape, "feature_index", None) == self.selected_index:
                        part = parts[getattr(shape, "part_index", 0)]
                        shape.position_list = [(lat, lon) for lon, lat in part.exterior.coords]
                        shape.draw()
                marker = self.curve_markers[handle_index]
                self._unregister_handle_items(marker)
                marker.set_position(float(control_lat), float(control_lon))
                self._register_handle_items(marker, "curve", handle_index)
                self.status_var.set("Curved boundary updated. Save to keep the change.")
            return "break"
        except Exception:
            return "break"

    def _finish_curve_drag(self, _event=None):
        if self.selected_index is not None and self.selected_index in self.gdf.index:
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
        self.vertex_handles = []

    def _show_vertex_markers(self):
        geom = self.gdf.loc[self.selected_index, self.geometry_name]
        if geom is None or geom.is_empty:
            return
        parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
        if not all(part.geom_type == "Polygon" for part in parts):
            self.status_var.set("Point editing is available for polygon features.")
            return
        self.vertex_handles = []
        for part_index, part in enumerate(parts):
            for vertex_index, (lon, lat) in enumerate(list(part.exterior.coords)[:-1]):
                marker = self.map_widget.set_marker(float(lat), float(lon),
                    marker_color_circle="#facc15", marker_color_outside="#263238")
                handle_index = len(self.vertex_markers)
                self.vertex_markers.append(marker)
                self.vertex_handles.append((part_index, vertex_index))
                self._register_handle_items(marker, "vertex", handle_index)

    def _register_handle_items(self, marker, handle_type, index):
        # Register both visible canvas shapes belonging to a map marker.
        for item in (getattr(marker, "polygon", None), getattr(marker, "big_circle", None)):
            if item:
                self._handle_items[item] = (handle_type, index)

    def _find_handle_at(self, x, y):
        # A forgiving hit area makes the small handles easier to grab.
        for item in reversed(self.map_widget.canvas.find_overlapping(x - 18, y - 42, x + 18, y + 12)):
            if item in self._handle_items:
                return self._handle_items[item]
        return None

    def _canvas_button_press(self, event):
        handle = self._find_handle_at(event.x, event.y)
        if handle is not None:
            self.active_drag_type, index = handle
            self.map_widget.fading_possible = False
            if self.active_drag_type == "vertex":
                self.active_vertex = index
                self._begin_vertex_drag(index, event)
            else:
                self.active_curve_edge = index
                self._begin_curve_drag(index, event)
            return "break"
        try:
            lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
            clicked_point = Point(float(lon), float(lat))
            hit_index = None
            for feature_index, geom in self.gdf.geometry.items():
                if geom is not None and not geom.is_empty and geom.geom_type in ("Polygon", "MultiPolygon") and geom.covers(clicked_point):
                    hit_index = feature_index
                    break
            # While drawing, map clicks always add drawing points. A click on
            # empty background may clear an old selection, but must not end drawing.
            if self.drawing:
                # Detect the first drawing node directly in the editor's canvas
                # handler. Relying only on TkinterMapView's map-click callback
                # can miss a click on the marker itself, preventing polygon closure.
                if len(self.draw_points) >= 3:
                    first_lat, first_lon = self.draw_points[0]
                    click_distance = ((float(lat) - first_lat) ** 2 + (float(lon) - first_lon) ** 2) ** 0.5
                    if click_distance < 0.00012:
                        self.finish_drawing()
                        return "break"
                if hit_index is None and self.selected_index is not None:
                    self.deselect_feature()
                    self._set_action("draw")
                    self.mode_var.set("DRAWING  |  Click boundary points; click the first point again to close")
                return self.map_widget.mouse_click(event)
            if hit_index is None:
                if self.selected_index is not None or self.action_mode is not None:
                    self.deselect_feature()
                    self.cancel_action()
                return self.map_widget.mouse_click(event)
            if self.action_mode == "move" and hit_index == self.selected_index:
                self._begin_polygon_move(event)
                return "break"
            if self.action_mode == "add_vertex" and hit_index == self.selected_index:
                self.map_widget.fading_possible = False
                return "break"
            if hit_index != self.selected_index:
                self.select_feature(hit_index)
                self._editor_click_claimed = True
                return "break"
            if self.action_mode == "move":
                self._begin_polygon_move(event)
                return "break"
        except Exception:
            if self.selected_index is not None and self.action_mode == "move":
                self.deselect_feature()
                self.cancel_action()
        return self.map_widget.mouse_click(event)

    def _canvas_mouse_move(self, event):
        if self._editor_click_claimed:
            return "break"
        if self.active_drag_type == "vertex" and self.active_vertex is not None:
            self._drag_vertex(self.active_vertex, event)
            return "break"
        if self.active_drag_type == "curve" and self.active_curve_edge is not None:
            self._drag_curve_handle(self.active_curve_edge, event)
            return "break"
        if self._move_start is not None:
            self._drag_polygon(event)
            return "break"
        if self.action_mode == "move":
            return "break"
        if self.action_mode == "add_vertex":
            self._update_vertex_preview(event)
            return "break"
        return self.map_widget.mouse_move(event)

    def _canvas_button_release(self, event):
        if self._editor_click_claimed:
            self._editor_click_claimed = False
            return "break"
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
        if self._move_start is not None:
            self._move_start = None
            self._move_original = None
            self.map_widget.fading_possible = True
            self.map_widget.canvas.configure(cursor="")
            self.status_var.set("Polygon repositioned. Save to keep the change.")
            return "break"
        if self.action_mode == "add_vertex" and self.selected_index is not None:
            try:
                lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
                self._insert_vertex_at(float(lat), float(lon))
            except Exception as exc:
                self.status_var.set(f"Could not add a boundary point: {exc}")
            self.map_widget.fading_possible = True
            return "break"
        if self.action_mode == "move":
            return "break"
        return self.map_widget.mouse_release(event)

    def _canvas_hover(self, event):
        if self.action_mode == "add_vertex":
            self._update_vertex_preview(event)
        elif self.action_mode == "move" and self.selected_index is not None:
            try:
                lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
                geom = self.gdf.loc[self.selected_index, self.geometry_name]
                can_move = geom is not None and geom.covers(Point(float(lon), float(lat)))
                self.map_widget.canvas.configure(cursor="fleur" if can_move else "")
            except Exception:
                self.map_widget.canvas.configure(cursor="")
        else:
            self.map_widget.canvas.configure(cursor="")
        return None

    def _begin_polygon_move(self, event):
        self._push_undo("move polygon")
        self._move_start = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
        self._move_original = self.gdf.loc[self.selected_index, self.geometry_name]
        self.map_widget.fading_possible = False
        self.map_widget.canvas.configure(cursor="fleur")
        self.map_widget.fading_possible = False
        self.mode_var.set("MOVE POLYGON  |  Drag to reposition without changing its shape")

    def _drag_polygon(self, event):
        if self._move_start is None or self._move_original is None:
            return
        lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
        start_lat, start_lon = self._move_start
        moved = translate(self._move_original, xoff=lon-start_lon, yoff=lat-start_lat)
        self.gdf.at[self.selected_index, self.geometry_name] = moved
        parts = list(moved.geoms) if moved.geom_type == "MultiPolygon" else [moved]
        for shape in self.feature_polygons:
            if getattr(shape, "feature_index", None) == self.selected_index:
                part = parts[getattr(shape, "part_index", 0)]
                shape.position_list = [(y, x) for x, y in part.exterior.coords]
                shape.draw()

    def _begin_vertex_drag(self, vertex_index, _event=None):
        self._push_undo("move polygon vertex")
        self.active_vertex = vertex_index
        self.mode_var.set("MOVING POINT  |  Drag the yellow handle; release to finish")
        return "break"

    def _finish_vertex_drag(self, _event=None):
        self.active_vertex = None
        if self.selected_index is not None:
            self.mode_var.set("SELECTED  |  Yellow points are editable corners — drag a point to move it")
        return "break"

    def _drag_vertex(self, handle_index, event):
        if not self.editing_vertices or self.selected_index is None:
            return "break"
        try:
            lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
            geom = self.gdf.loc[self.selected_index, self.geometry_name]
            parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
            part_index, vertex_index = self.vertex_handles[handle_index]
            coords = list(parts[part_index].exterior.coords)[:-1]
            coords[vertex_index] = (float(lon), float(lat))
            changed_part = Polygon(coords)
            if not changed_part.is_valid:
                return "break"
            parts[part_index] = changed_part
            updated = MultiPolygon(parts) if geom.geom_type == "MultiPolygon" else changed_part
            self.gdf.at[self.selected_index, self.geometry_name] = updated
            marker = self.vertex_markers[handle_index]
            self._unregister_handle_items(marker)
            marker.set_position(float(lat), float(lon))
            self._register_handle_items(marker, "vertex", handle_index)
            for shape in self.feature_polygons:
                if getattr(shape, "feature_index", None) == self.selected_index:
                    part = parts[getattr(shape, "part_index", 0)]
                    shape.position_list = [(y, x) for x, y in part.exterior.coords]
                    shape.draw()
            self.status_var.set("Boundary point moved. Save to keep the change.")
        except Exception as exc:
            self.status_var.set(f"Could not move that point: {exc}")
        return "break"

    def draw_existing_features(self):
        for feature_index, row in self.gdf.iterrows():
            geom = row[self.geometry_name]
            if geom is None or geom.is_empty:
                continue
            if geom.geom_type == "Polygon":
                self._add_polygon(geom, feature_index)
            elif geom.geom_type == "MultiPolygon":
                for part_index, part in enumerate(geom.geoms):
                    self._add_polygon(part, feature_index, part_index)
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

    def deselect_feature(self):
        self.selected_index = None
        self.editing_vertices = False
        self.editing_curves = False
        self._move_start = None
        self._move_original = None
        self.active_drag_type = None
        self.active_vertex = None
        self.active_curve_edge = None
        self._clear_vertex_markers()
        self._clear_curve_markers()
        self._set_action(None)
        self.map_widget.canvas.configure(cursor="")
        for shape in self.feature_polygons:
            shape.outline_color, shape.fill_color, shape.border_width = "#315b78", "#b9dff5", 2
            shape.draw()
            if getattr(shape, "canvas_polygon", None):
                self.map_widget.canvas.itemconfigure(shape.canvas_polygon, fill="#b9dff5", outline="#315b78", width=2, stipple="gray25")
        self.mode_var.set("READY  |  Select a polygon or choose a tool")
        self.status_var.set("Selection cleared.")

    def cancel_action(self, keep_selection=False):
        self.cancel_drawing()
        if self._vertex_preview is not None:
            try:
                self._vertex_preview.delete()
            except Exception:
                pass
            self._vertex_preview = None
        self.editing_vertices = False
        self.editing_curves = False
        self._clear_vertex_markers()
        self._clear_curve_markers()
        self._set_action(None)
        self.map_widget.canvas.configure(cursor="")
        if not keep_selection:
            self.mode_var.set("READY  |  Select a polygon or choose a tool")

    def start_move_polygon(self):
        if self.action_mode == "move":
            self.deselect_feature()
            return
        if self.selected_index is None:
            self._showinfo("Select a polygon", "Click a polygon on the map first.")
            return
        self.cancel_action(keep_selection=True)
        self._set_action("move")
        self.mode_var.set("MOVE POLYGON  |  Drag inside the selected polygon")
        self.status_var.set("Drag inside the selected polygon to move it without changing its shape.")

    def start_add_vertex(self):
        if self.action_mode == "add_vertex":
            self.deselect_feature()
            return
        if self.selected_index is None:
            self._showinfo("Select a polygon", "Select a polygon first.")
            return
        geom = self.gdf.loc[self.selected_index, self.geometry_name]
        if geom is None or geom.geom_type not in ("Polygon", "MultiPolygon"):
            self._showinfo("Select a polygon", "Add point is available for Polygon and MultiPolygon features.")
            return
        self.cancel_action(keep_selection=True)
        self._set_action("add_vertex")
        self._show_vertex_markers()
        self._vertex_preview = self.map_widget.set_marker(geom.centroid.y, geom.centroid.x,
            marker_color_circle="#ff8c00", marker_color_outside="#ffffff")
        self.mode_var.set("ADD POINT  |  Hover over the boundary and click to insert a point")
        self.status_var.set("The orange preview snaps to the nearest position on the boundary.")

    def _update_vertex_preview(self, event):
        if self.action_mode != "add_vertex" or self.selected_index is None or self._vertex_preview is None:
            return
        try:
            lat, lon = self.map_widget.convert_canvas_coords_to_decimal_coords(event.x, event.y)
            geom = self.gdf.loc[self.selected_index, self.geometry_name]
            parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
            nearest = nearest_points(min((part.exterior for part in parts),
                key=lambda ring: ring.distance(Point(lon, lat))), Point(lon, lat))[0]
            self._vertex_preview.set_position(float(nearest.y), float(nearest.x))
        except Exception:
            pass

    def _insert_vertex_at(self, lat, lon):
        geom = self.gdf.loc[self.selected_index, self.geometry_name]
        parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
        click_point = Point(lon, lat)
        part_index = min(range(len(parts)), key=lambda i: parts[i].exterior.distance(click_point))
        part = parts[part_index]
        point = nearest_points(part.exterior, click_point)[0]
        coords = list(part.exterior.coords)[:-1]
        best_i, best_d = 0, float("inf")
        for i in range(len(coords)):
            d = LineString([coords[i], coords[(i + 1) % len(coords)]]).distance(point)
            if d < best_d:
                best_i, best_d = i, d
        coords.insert(best_i + 1, (point.x, point.y))
        updated_part = Polygon(coords)
        if not updated_part.is_valid:
            self.status_var.set("That point would make the polygon invalid; try another position.")
            return
        parts[part_index] = updated_part
        updated = MultiPolygon(parts) if geom.geom_type == "MultiPolygon" else updated_part
        self._push_undo("add polygon vertex")
        selected = self.selected_index
        self.gdf.at[selected, self.geometry_name] = updated
        self._redraw_features()
        self.select_feature(selected)
        self.start_add_vertex()
        self.status_var.set("Boundary point added. Existing corners and the new point are shown. Click another boundary position to add more, or click Add point again to finish.")

    def start_drawing(self):
        self.cancel_drawing()
        self.drawing = True
        self._set_action("draw")
        self.mode_var.set("DRAWING  |  Click boundary points; click the first point again to close")
        self.status_var.set("Click around the boundary. The first point is marked; click it again to finish.")

    def map_clicked(self, coordinates):
        if self.action_mode == "add_vertex" and self.selected_index is not None:
            self._insert_vertex_at(float(coordinates[0]), float(coordinates[1]))
            return
        if not self.drawing:
            if self.selected_index is not None:
                clicked = Point(float(coordinates[1]), float(coordinates[0]))
                inside_any = False
                for geom in self.gdf.geometry:
                    if geom is not None and not geom.is_empty and geom.geom_type in ("Polygon", "MultiPolygon"):
                        if geom.covers(clicked):
                            inside_any = True
                            break
                if not inside_any:
                    self.deselect_feature()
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
        if self.action_mode == "draw":
            self._set_action(None)

    def finish_drawing(self):
        if not self.drawing:
            self.status_var.set("Choose Draw polygon before adding points.")
            return
        if len(self.draw_points) < 3:
            self._showwarning("Not enough points", "A polygon needs at least three points.")
            return
        polygon = Polygon([(lon, lat) for lat, lon in self.draw_points])
        if not polygon.is_valid:
            self._showwarning(
                "Polygon needs checking",
                "The boundary crosses over itself or is otherwise invalid. Undo a point or cancel and draw it again.",
            )
            return
        self.cancel_drawing()
        self._pending_polygon = self.map_widget.set_polygon(
            [(lat, lon) for lon, lat in polygon.exterior.coords],
            fill_color="#b9dff5", outline_color="#e34a33", border_width=3,
        )
        self.mode_var.set("NEW POLYGON  |  Enter its attributes")
        self.open_attribute_form(polygon)

    def open_attribute_form(self, polygon, feature_index=None):
        editing_existing = feature_index is not None
        dialog = tk.Toplevel(self.window)
        dialog.title("Edit polygon attributes" if editing_existing else "Enter new shape attributes")
        dialog.geometry("540x620")
        dialog.transient(self.window)
        dialog.wait_visibility()
        dialog.lift()
        dialog.attributes("-topmost", True)
        dialog.after(250, lambda: dialog.attributes("-topmost", False))
        dialog.focus_force()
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
                    self._push_undo("edit polygon attributes")
                    for column, value in row.items():
                        self.gdf.at[feature_index, column] = value
                    self.gdf.at[feature_index, self.geometry_name] = polygon
                    self._redraw_features()
                    self.select_feature(feature_index)
                else:
                    self._push_undo("create polygon")
                    new_row = gpd.GeoDataFrame([row], geometry=self.geometry_name, crs="EPSG:4326")
                    self.gdf = gpd.GeoDataFrame(
                        pd.concat([self.gdf, new_row], ignore_index=True),
                        geometry=self.geometry_name,
                        crs="EPSG:4326",
                    )
                    if getattr(self, "_pending_polygon", None) is not None:
                        try:
                            self._pending_polygon.delete()
                        except Exception:
                            pass
                        self._pending_polygon = None
                    self._redraw_features()
                    self.select_feature(self.gdf.index[-1])
                    self.mode_var.set("NEW POLYGON ADDED  |  Polygon remains visible on the map")
                dialog.destroy()
                self.status_var.set(
                    f"Polygon {'updated' if editing_existing else 'added'}. Layer contains {len(self.gdf):,} features. Save to a new GeoJSON file."
                )
            except Exception as exc:
                self._showerror("Could not add polygon", f"Please check the values you entered.\n\n{exc}", parent=dialog)

        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Add field", command=lambda: self._manage_fields(dialog, polygon, feature_index, "add")).pack(side="left")
        ttk.Button(buttons, text="Remove field", command=lambda: self._manage_fields(dialog, polygon, feature_index, "remove")).pack(side="left", padx=5)
        ttk.Button(buttons, text="Save changes" if editing_existing else "Add polygon", command=save_attributes).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=lambda: self._cancel_attribute_dialog(dialog, editing_existing)).pack(side="right", padx=8)

    def _cancel_attribute_dialog(self, dialog, editing_existing):
        if not editing_existing and getattr(self, "_pending_polygon", None) is not None:
            try:
                self._pending_polygon.delete()
            except Exception:
                pass
            self._pending_polygon = None
        dialog.destroy()
        self._set_action(None)
        self.mode_var.set("READY  |  Select a polygon or choose a tool")

    def _manage_fields(self, dialog, polygon, feature_index, action):
        from tkinter import simpledialog
        if action == "add":
            name = simpledialog.askstring("Add attribute field", "New field name:", parent=dialog)
            if not name:
                return
            name = name.strip()
            if not name or name == self.geometry_name or name in self.gdf.columns:
                self._showwarning("Field not added", "Enter a new, unique field name.", parent=dialog)
                return
            self._push_undo("add attribute field")
            self.gdf[name] = None
        else:
            removable = [str(c) for c in self.gdf.columns if c not in {self.geometry_name, "Location Code"}]
            if not removable:
                self._showinfo("No removable fields", "Location Code is permanent.", parent=dialog)
                return
            name = simpledialog.askstring("Remove attribute field",
                "Type the exact field name to remove:\n" + ", ".join(removable), parent=dialog)
            if not name or name not in removable:
                return
            self._push_undo("remove attribute field")
            self.gdf = self.gdf.drop(columns=[name])
        dialog.destroy()
        self.open_attribute_form(polygon, feature_index)


    def import_svg(self, path=None):
        if path is None:
            path = filedialog.askopenfilename(parent=self.window, title="Import GIS SVG",
                filetypes=[("SVG files", "*.svg"), ("All files", "*.*")])
        if not path:
            return
        try:
            root = ET.parse(path).getroot()
            crs_text = root.attrib.get("data-crs-wkt") or root.attrib.get("data-crs") or "EPSG:4326"
            records = []
            for node in root.iter():
                geometry_text = node.attrib.get("data-geometry-wkt")
                if geometry_text:
                    row = json.loads(node.attrib.get("data-attributes", "{}"))
                    row[self.geometry_name] = shapely_wkt.loads(geometry_text)
                    records.append(row)
            if not records:
                raise ValueError("This SVG has no embedded GIS data. The map editor can import SVG files exported by this app; ordinary graphic SVGs do not contain a map location or coordinate system.")
            imported = gpd.GeoDataFrame(records, geometry=self.geometry_name, crs=crs_text).to_crs("EPSG:4326")
            self._push_undo("import SVG")
            self.gdf = imported
            if "Location Code" not in self.gdf.columns:
                self.gdf["Location Code"] = None
            self.selected_index = None
            self._redraw_features()
            self.zoom_to_data()
            self.status_var.set(f"Imported {len(self.gdf):,} features from SVG.")
            self.mode_var.set("SVG IMPORTED  |  Select a polygon or choose a tool")
        except Exception as exc:
            self._showerror("Could not import SVG", str(exc))

    def _svg_geometry_markup(self, geom, tx, ty):
        if geom is None or geom.is_empty:
            return ""
        if geom.geom_type == "Polygon":
            paths = []
            for ring in [geom.exterior, *geom.interiors]:
                pts = [(tx(x), ty(y)) for x, y, *_ in ring.coords]
                paths.append("M " + " L ".join(f"{x:.3f},{y:.3f}" for x, y in pts) + " Z")
            return f'<path d="{" ".join(paths)}" fill-rule="evenodd"/>'
        if geom.geom_type in ("LineString", "LinearRing"):
            pts = [(tx(x), ty(y)) for x, y, *_ in geom.coords]
            return '<path d="M ' + " L ".join(f"{x:.3f},{y:.3f}" for x, y in pts) + '" fill="none"/>'
        if geom.geom_type == "Point":
            return f'<circle cx="{tx(geom.x):.3f}" cy="{ty(geom.y):.3f}" r="2.5"/>'
        if hasattr(geom, "geoms"):
            return "".join(self._svg_geometry_markup(part, tx, ty) for part in geom.geoms)
        return ""

    def _shape_svg_id(self, row, index):
        value = row.get("Location Code")
        raw = "" if value is None or pd.isna(value) else str(value).strip()
        raw = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)
        raw = re.sub(r"_+", "_", raw).strip("_.-")
        if not raw:
            raw = f"shape_{index}"
        if not re.match(r"[A-Za-z_]", raw):
            raw = "shape_" + raw
        return raw

    def _map_canvas_point(self, lon, lat):
        zoom = round(self.map_widget.zoom)
        tile_x, tile_y = decimal_to_osm(lat, lon, zoom)
        left, top = self.map_widget.upper_left_tile_pos
        right, bottom = self.map_widget.lower_right_tile_pos
        span_x = max(right - left, 1e-12)
        span_y = max(bottom - top, 1e-12)
        x = (tile_x - left) / span_x * self.map_widget.canvas.winfo_width()
        y = (tile_y - top) / span_y * self.map_widget.canvas.winfo_height()
        return x, y

    def _map_canvas_geometry_markup(self, geom):
        if geom is None or geom.is_empty:
            return ""
        kind = geom.geom_type
        if kind == "Polygon":
            parts = [geom.exterior, *geom.interiors]
            paths = []
            for ring in parts:
                points = [self._map_canvas_point(lon, lat)
                          for lon, lat, *_ in ring.coords]
                if points:
                    paths.append("M " + " L ".join(f"{x:.2f},{y:.2f}" for x, y in points) + " Z")
            return f'<path d="{" ".join(paths)}" fill="#d9e7f5" fill-opacity="0.58" stroke="#23415f" stroke-width="2" fill-rule="evenodd"/>'
        if kind in ("LineString", "LinearRing"):
            points = [self.map_widget.convert_coordinates_to_canvas(lat, lon)
                      for lon, lat, *_ in geom.coords]
            if len(points) < 2:
                return ""
            d = "M " + " L ".join(f"{x:.2f},{y:.2f}" for x, y in points)
            return f'<path d="{d}" fill="none" stroke="#23415f" stroke-width="2"/>'
        if kind == "Point":
            x, y = self._map_canvas_point(geom.x, geom.y)
            return f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4" fill="#e34a33" stroke="#ffffff" stroke-width="1"/>'
        if hasattr(geom, "geoms"):
            return "".join(self._map_canvas_geometry_markup(part) for part in geom.geoms)
        return ""

    def _capture_map_background_png(self):
        self.window.update_idletasks()
        self.map_widget.canvas.update()
        canvas = self.map_widget.canvas
        hidden = set(self._handle_items.keys())
        # Hide transient editing handles from the exported map image.
        for marker in [self._vertex_preview] + list(self.vertex_markers) + list(self.curve_markers):
            if marker is None:
                continue
            for attr in ("polygon", "big_circle", "text"):
                item = getattr(marker, attr, None)
                if item:
                    hidden.add(item)
        old_states = {}
        try:
            for item in hidden:
                try:
                    old_states[item] = canvas.itemcget(item, "state")
                    canvas.itemconfigure(item, state="hidden")
                except Exception:
                    pass
            self.window.update()
            bbox = (canvas.winfo_rootx(), canvas.winfo_rooty(),
                    canvas.winfo_rootx() + canvas.winfo_width(),
                    canvas.winfo_rooty() + canvas.winfo_height())
            image = ImageGrab.grab(bbox=bbox, all_screens=True, include_layered_windows=True)
            output = io.BytesIO()
            image.save(output, format="PNG")
            return image.width, image.height, base64.b64encode(output.getvalue()).decode("ascii")
        finally:
            for item, state in old_states.items():
                try:
                    canvas.itemconfigure(item, state=state)
                except Exception:
                    pass

    def save_svg(self):
        path = filedialog.asksaveasfilename(parent=self.window, title="Save edited layer as SVG",
            initialfile="edited_layer.svg", defaultextension=".svg",
            filetypes=[("SVG files", "*.svg")])
        if not path:
            return
        try:
            if self.gdf.empty:
                raise ValueError("There are no features to export.")
            crs = html.escape(self.gdf.crs.to_wkt() if self.gdf.crs else "EPSG:4326", quote=True)
            elements = []
            if self.include_background_var.get():
                width, height, image_data = self._capture_map_background_png()
                elements.append(
                    f'<image x="0" y="0" width="{width}" height="{height}" '
                    f'href="data:image/png;base64,{image_data}" '
                    f'xlink:href="data:image/png;base64,{image_data}"/>'
                )
                elements.append(
                    f'<rect x="5" y="{height-23}" width="{min(width-10, 980)}" height="18" '
                    'fill="#ffffff" fill-opacity="0.88"/>'
                )
                elements.append(
                    f'<text x="10" y="{height-10}" font-family="Arial" font-size="10" fill="#263238">'
                    f'{html.escape(self.attribution.cget("text"))}</text>'
                )
                for index, (_, row) in enumerate(self.gdf.iterrows(), 1):
                    geom = row[self.geometry_name]
                    attrs = {}
                    for col in self.gdf.columns:
                        if col == self.geometry_name:
                            continue
                        value = row[col]
                        attrs[str(col)] = None if pd.isna(value) else (value.item() if hasattr(value, "item") else value)
                    metadata = (
                        f' data-geometry-wkt="{html.escape(geom.wkt, quote=True)}"'
                        f' data-attributes="{html.escape(json.dumps(attrs, default=str), quote=True)}"'
                    )
                    shape_id = html.escape(self._shape_svg_id(row, index), quote=True)
                    markup = self._map_canvas_geometry_markup(geom)
                    elements.append(f'<g id="{shape_id}"{metadata}>{markup}</g>')
                svg = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                    f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                    f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" data-crs-wkt="{crs}">\n'
                    + "\n".join(elements) + '\n</svg>\n')
            else:
                minx, miny, maxx, maxy = self.gdf.total_bounds
                dx, dy = max(maxx-minx, 1e-12), max(maxy-miny, 1e-12)
                scale = min(960.0/dx, 960.0/dy)
                ox, oy = (1000.0-dx*scale)/2, (1000.0-dy*scale)/2
                tx = lambda x: ox + (x-minx)*scale
                ty = lambda y: 1000.0 - (oy + (y-miny)*scale)
                for index, (_, row) in enumerate(self.gdf.iterrows(), 1):
                    geom = row[self.geometry_name]
                    attrs = {}
                    for col in self.gdf.columns:
                        if col == self.geometry_name:
                            continue
                        value = row[col]
                        attrs[str(col)] = None if pd.isna(value) else (value.item() if hasattr(value, "item") else value)
                    metadata = (
                        f' data-geometry-wkt="{html.escape(geom.wkt, quote=True)}"'
                        f' data-attributes="{html.escape(json.dumps(attrs, default=str), quote=True)}"'
                    )
                    markup = self._svg_geometry_markup(geom, tx, ty)
                    if markup:
                        shape_id = html.escape(self._shape_svg_id(row, index), quote=True)
                        elements.append(f'<g id="{shape_id}"{metadata}>{markup}</g>')
                svg = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                    f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                    f'width="1000" height="1000" viewBox="0 0 1000 1000" data-crs-wkt="{crs}">\n'
                    '<g fill="#d9e7f5" stroke="#23415f" stroke-width="1" stroke-linejoin="round">\n'
                    + "\n".join(elements) + '\n</g>\n</svg>\n')
            Path(path).write_text(svg, encoding="utf-8")
            self.status_var.set(f"Exported {len(self.gdf):,} shapes to SVG.")
            mode = "with the current map background" if self.include_background_var.get() else "with editable vector shapes"
            self._showinfo("SVG saved", f"Saved SVG {mode} to:\n{path}")
        except Exception as exc:
            self._showerror("Could not save SVG", str(exc))

    def save_gdb(self):
        path = filedialog.asksaveasfilename(parent=self.window, title="Save updated File Geodatabase",
            initialfile="edited_layer.gdb", defaultextension=".gdb",
            filetypes=[("File Geodatabase", "*.gdb")])
        if not path:
            return
        if not path.lower().endswith(".gdb"):
            path += ".gdb"
        try:
            self.gdf.to_file(path, layer=Path(path).stem, driver="OpenFileGDB", index=False)
            self.status_var.set(f"Saved {len(self.gdf):,} features to {path}")
            self._showinfo("File Geodatabase saved",
                f"Saved {len(self.gdf):,} features to:\n{path}\n\nYour original file has not been changed.")
        except Exception as exc:
            self._showerror("Could not save File Geodatabase",
                f"{exc}\n\nThe GDAL build must include write support for OpenFileGDB.")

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
            self._showinfo(
                "Updated GeoJSON saved",
                f"Your updated layer has been saved to:\n{path}\n\nFeatures: {len(self.gdf):,}\nCoordinate system: WGS84 (EPSG:4326).\n\nYour original file has not been changed.",
                parent=self.window,
            )
        except Exception as exc:
            self._showerror("Could not save GeoJSON", str(exc), parent=self.window)
