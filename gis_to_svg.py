import html
import json
import re
import sys
import xml.etree.ElementTree as ET
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import geopandas as gpd
import pandas as pd
from PIL import Image, ImageTk
from shapely import wkt as shapely_wkt

from map_editor import MapEditor

# Used only when a File Geodatabase layer has no CRS metadata. This assigns
# the CRS without changing/reprojecting any coordinate values.
AIRPORTGRID2007_WKT = '''PROJCRS["AirportGrid2007",
    BASEGEOGCRS["OSGB36",
        DATUM["Ordnance Survey of Great Britain 1936",
            ELLIPSOID["Airy 1830",6377563.396,299.3249646,LENGTHUNIT["metre",1]]],
        PRIMEM["Greenwich",0,ANGLEUNIT["degree",0.0174532925199433]],
        ID["EPSG",4277]],
    CONVERSION["AirportGrid2007",
        METHOD["Transverse Mercator",ID["EPSG",9807]],
        PARAMETER["Latitude of natural origin",51.4701102238889,ANGLEUNIT["degree",0.0174532925199433],ID["EPSG",8801]],
        PARAMETER["Longitude of natural origin",-0.06958333333336,ANGLEUNIT["degree",0.0174532925199433],ID["EPSG",8802]],
        PARAMETER["Scale factor at natural origin",1,SCALEUNIT["unity",1],ID["EPSG",8805]],
        PARAMETER["False easting",33880.899,LENGTHUNIT["metre",1],ID["EPSG",8806]],
        PARAMETER["False northing",5568.182,LENGTHUNIT["metre",1],ID["EPSG",8807]]],
    CS[Cartesian,2],
        AXIS["easting (E)",east,ORDER[1],LENGTHUNIT["metre",1]],
        AXIS["northing (N)",north,ORDER[2],LENGTHUNIT["metre",1]]]
'''


class GIS2SVG:
    def __init__(self, root):
        self.root = root
        root.title("GIS and SVG Tool")
        root.minsize(680, 520)
        root.configure(bg="#f3f6f7")
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#f3f6f7")
        style.configure("TLabel", background="#f3f6f7", foreground="#173746")
        style.configure("TLabelframe", background="#f3f6f7", foreground="#173746")
        style.configure("TLabelframe.Label", background="#f3f6f7", foreground="#007f7b",
                        font=("Segoe UI", 10, "bold"))
        style.configure("TButton", padding=(11, 7), background="#ffffff",
                        foreground="#173746", borderwidth=0, font=("Segoe UI", 9))
        style.map("TButton", background=[("active", "#e5f3f2"), ("pressed", "#d2e9e7")],
                  foreground=[("active", "#0d5554")])
        style.configure("Accent.TButton", padding=(13, 8), background="#ffffff",
                        foreground="#173746", borderwidth=0, font=("Segoe UI", 9))
        style.map("Accent.TButton", background=[("active", "#edf2f3"), ("pressed", "#e1e9eb")])
        style.configure("Toolbar.TButton", padding=(10, 7), background="#ffffff",
                        foreground="#173746", borderwidth=0, font=("Segoe UI", 9))
        style.map("Toolbar.TButton", background=[("active", "#e5f3f2")])
        style.configure("TCombobox", padding=5)
        self.window_settings = Path.home() / "AppData" / "Local" / "GIStoSVG" / "main_window.json"
        if not self.window_settings.parent.exists():
            self.window_settings = Path.home() / ".gis_to_svg" / "main_window.json"
        try:
            saved = json.loads(self.window_settings.read_text(encoding="utf-8"))
            root.geometry(saved.get("geometry", "760x600"))
            if saved.get("maximized", True):
                root.state("zoomed")
        except Exception:
            root.geometry("760x600")
            try:
                root.state("zoomed")
            except tk.TclError:
                pass
        root.protocol("WM_DELETE_WINDOW", self.close_window)
        self.source = None
        self.gdf = None
        self.build_ui()

    def close_window(self):
        try:
            self.window_settings.parent.mkdir(parents=True, exist_ok=True)
            self.window_settings.write_text(json.dumps({
                "geometry": self.root.geometry(),
                "maximized": self.root.state() == "zoomed",
            }), encoding="utf-8")
        except Exception:
            pass
        self.root.destroy()

    def build_ui(self):
        viewport = ttk.Frame(self.root)
        viewport.pack(fill="both", expand=True)
        canvas = tk.Canvas(viewport, background="#f3f6f7", highlightthickness=0)
        scrollbar = ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        main = ttk.Frame(canvas, padding=18)
        window_id = canvas.create_window((0, 0), window=main, anchor="nw")
        main.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window_id, width=event.width))
        canvas.bind_all("<MouseWheel>", lambda event: canvas.yview_scroll(int(-event.delta / 120), "units") if event.widget.winfo_toplevel() == self.root else None)
        brand = tk.Frame(main, bg="#ffffff", padx=18, pady=12,
                         highlightbackground="#d8e2e5", highlightthickness=1)
        brand.pack(fill="x", pady=(0, 14))
        self._load_brand_logo(brand, height=46)
        tk.Label(brand, text="GIS and SVG Tool", bg="#ffffff", fg="#173746", font=("Segoe UI", 12, "bold")).pack(side="left", padx=20)
        self._load_civicon_app_icon(brand)
        ttk.Label(main, text="GIS and SVG Tool", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(main, text="Convert, edit and export GIS layers using familiar file formats.", wraplength=700).pack(anchor="w", pady=(4, 16))
        f = ttk.LabelFrame(main, text="1. Input", padding=12)
        f.pack(fill="x", pady=5)
        self.file_label = ttk.Label(f, text="No input selected", wraplength=510)
        self.file_label.pack(side="top", anchor="w", fill="x", expand=True, pady=(0, 8))
        buttons = ttk.Frame(f)
        buttons.pack(side="top", anchor="w", fill="x")
        ttk.Button(buttons, text="Choose GeoJSON", command=self.choose_geojson, style="Toolbar.TButton").pack(side="left")
        ttk.Button(buttons, text="Choose File Geodatabase", command=self.choose_gdb, style="Toolbar.TButton").pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Import SVG", command=self.import_svg_to_editor, style="Accent.TButton").pack(side="left", padx=(8, 0))
        l = ttk.LabelFrame(main, text="2. Layer", padding=12)
        l.pack(fill="x", pady=5)
        self.layer_var = tk.StringVar()
        self.layer_combo = ttk.Combobox(l, textvariable=self.layer_var, state="readonly")
        self.layer_combo.pack(fill="x")
        self.layer_combo.bind("<<ComboboxSelected>>", self.load_layer)
        p = ttk.LabelFrame(main, text="3. Shape naming", padding=12)
        p.pack(fill="x", pady=5)
        ttk.Label(p, text="Choose an attribute from the selected layer to use as each SVG shape ID:").pack(anchor="w")
        self.field_var = tk.StringVar()
        self.field_combo = ttk.Combobox(p, textvariable=self.field_var, state="readonly")
        self.field_combo.pack(fill="x", pady=(5, 8))
        self.unique_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(p, text="Make duplicate IDs unique (append _2, _3, etc.)", variable=self.unique_var).pack(anchor="w")
        self.metadata_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(p, text="Preserve original value as data-name metadata", variable=self.metadata_var).pack(anchor="w", pady=(3, 0))
        o = ttk.LabelFrame(main, text="4. Output", padding=12)
        o.pack(fill="x", pady=5)
        self.output_var = tk.StringVar()
        ttk.Label(o, text="Output folder and filename (without extension):").pack(anchor="w")
        outrow = ttk.Frame(o)
        outrow.pack(fill="x", pady=(5, 0))
        ttk.Entry(outrow, textvariable=self.output_var).pack(side="left", fill="x", expand=True)
        ttk.Button(outrow, text="Browse…", command=self.choose_output).pack(side="right", padx=(8, 0))
        bottom = ttk.Frame(main)
        bottom.pack(fill="x", pady=(14, 4))
        actionrow1 = ttk.Frame(bottom)
        actionrow1.pack(fill="x", pady=(0, 5))
        ttk.Button(actionrow1, text="Convert to SVG", command=self.convert, style="Accent.TButton").pack(side="left")
        ttk.Button(actionrow1, text="Export GeoJSON", command=self.export_geojson, style="Toolbar.TButton").pack(side="left", padx=(8, 0))
        actionrow2 = ttk.Frame(bottom)
        actionrow2.pack(fill="x")
        ttk.Button(actionrow2, text="Export File Geodatabase", command=self.export_gdb, style="Toolbar.TButton").pack(side="left")
        ttk.Button(actionrow2, text="Open Map Editor", command=self.open_map_editor, style="Toolbar.TButton").pack(side="left", padx=(8, 0))
        self.status = ttk.Label(bottom, text="Ready", foreground="#555")
        self.status.pack(side="left", padx=12, pady=(5, 0))
        ttk.Label(main, text="Supports points, lines, polygons and multi-geometries. For a .gdb layer with no CRS, AirportGrid2007 is assigned automatically (coordinates are not reprojected). GeoJSON CRS information is preserved.", wraplength=700, foreground="#555").pack(anchor="w", pady=(10, 0))

    def output_base_path(self):
        """Return the chosen output path without a GIS file extension."""
        value = self.output_var.get().strip()
        if not value:
            return ""
        path = Path(value)
        if path.suffix.lower() in {".svg", ".geojson", ".json"}:
            path = path.with_suffix("")
        return str(path)

    def choose_output(self):
        """Choose the output folder and base filename once for either export type."""
        initial = self.output_base_path() or "output"
        path = filedialog.asksaveasfilename(
            title="Choose output location and filename",
            initialfile=Path(initial).name,
            initialdir=str(Path(initial).parent) if Path(initial).parent.exists() else None,
            filetypes=[("All files", "*.*")],
        )
        if path:
            self.output_var.set(str(Path(path).with_suffix("")) if Path(path).suffix else path)

    def choose_geojson(self):
        """Choose an individual GeoJSON/JSON file."""
        path = filedialog.askopenfilename(
            title="Choose GeoJSON file",
            filetypes=[("GeoJSON files", "*.geojson *.json"), ("All files", "*.*")],
        )
        if path:
            self.load_input(path)

    def choose_gdb(self):
        """Choose the .gdb directory itself, without browsing inside it."""
        path = filedialog.askdirectory(
            title="Select the File Geodatabase (.gdb) folder",
            mustexist=True,
        )
        if path:
            if not Path(path).name.lower().endswith(".gdb"):
                messagebox.showwarning(
                    "Select a .gdb folder",
                    "Please select the folder whose name ends in .gdb.",
                )
                return
            self.load_input(path)

    def load_input(self, path):
        """Load a selected GeoJSON file or File Geodatabase folder."""
        self.source = path
        self.file_label.config(text=path)
        src = Path(path)
        self.output_var.set(str(src.with_suffix("") if src.is_file() else src.parent / src.stem))
        try:
            self.layers = [str(n) for n in gpd.list_layers(path)["name"]] if src.is_dir() and src.name.lower().endswith(".gdb") else ["(default layer)"]
            if not self.layers:
                raise ValueError("No readable layers were found.")
            self.layer_combo["values"] = self.layers
            self.layer_combo.current(0)
            self.load_layer()
        except Exception as e:
            self.gdf = None
            messagebox.showerror("Could not read input", self.error_message(e))

    def load_layer(self, _event=None):
        if not self.source or Path(self.source).suffix.lower() == ".svg":
            return
        try:
            name = self.layer_var.get()
            self.gdf = gpd.read_file(self.source, layer=None if name == "(default layer)" else name)
            is_gdb = Path(self.source).is_dir() and Path(self.source).name.lower().endswith(".gdb")
            crs_note = ""
            if is_gdb and self.gdf.crs is None:
                self.gdf = self.gdf.set_crs(AIRPORTGRID2007_WKT)
                crs_note = " | AirportGrid2007 assigned"
            if self.gdf.empty:
                raise ValueError("The selected layer contains no features.")
            fields = [str(c) for c in self.gdf.columns if c != self.gdf.geometry.name]
            if not fields:
                raise ValueError("No attribute fields were found.")
            self.field_combo["values"] = fields
            # Prefer Location Code when present, otherwise select the first real field.
            preferred = next((i for i, field in enumerate(fields)
                              if field.strip().casefold() == "location code"), 0)
            self.field_combo.current(preferred)
            self.status.config(text=f"{len(self.gdf):,} features loaded | {len(fields)} attributes{crs_note}")
        except Exception as e:
            self.gdf = None
            messagebox.showerror("Could not load layer", self.error_message(e))

    @staticmethod
    def error_message(e):
        return f"{e}\n\nFor a File Geodatabase, select the .gdb folder itself. The GDAL/Pyogrio driver must support its version."

    @staticmethod
    def safe_id(value, index):
        raw = "" if value is None else str(value).strip()
        if not raw or raw.lower() in {"nan", "none", "null"}:
            raw = f"feature_{index}"
        result = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)
        result = re.sub(r"_+", "_", result).strip("_.-") or f"feature_{index}"
        if not re.match(r"[A-Za-z_]", result):
            result = "feature_" + result
        return result

    @classmethod
    def coords(cls, geom):
        if geom is None or geom.is_empty:
            return []
        kind = geom.geom_type
        if kind == "Point":
            return [(geom.x, geom.y)]
        if kind in ("LineString", "LinearRing"):
            return [(x, y) for x, y, *_ in geom.coords]
        if kind == "Polygon":
            out = []
            for ring in [geom.exterior, *geom.interiors]:
                out.extend((x, y) for x, y, *_ in ring.coords)
            return out
        if hasattr(geom, "geoms"):
            return [p for part in geom.geoms for p in cls.coords(part)]
        return []

    @staticmethod
    def ring_path(ring, tx, ty):
        pts = [(tx(x), ty(y)) for x, y, *_ in ring.coords]
        return "M " + " L ".join(f"{x:.2f},{y:.2f}" for x, y in pts) + " Z" if pts else ""

    def geometry_markup(self, geom, tx, ty):
        if geom is None or geom.is_empty:
            return ""
        kind = geom.geom_type
        if kind == "Point":
            return f'<circle cx="{tx(geom.x):.2f}" cy="{ty(geom.y):.2f}" r="2.5" />'
        if kind in ("LineString", "LinearRing"):
            pts = [(tx(x), ty(y)) for x, y, *_ in geom.coords]
            d = "M " + " L ".join(f"{x:.2f},{y:.2f}" for x, y in pts)
            return f'<path d="{d}" />'
        if kind == "Polygon":
            paths = [self.ring_path(geom.exterior, tx, ty)]
            paths += [self.ring_path(r, tx, ty) for r in geom.interiors]
            return f'<path d="{" ".join(paths)}" fill-rule="evenodd" />'
        if hasattr(geom, "geoms"):
            return "".join(self.geometry_markup(part, tx, ty) for part in geom.geoms)
        return ""


    def _load_brand_logo(self, parent, height=46):
        try:
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
            logo_path = base / "assets" / "CiviconLogoTransparent.png"
            image = Image.open(logo_path).convert("RGBA")
            width = max(1, int(image.width * height / image.height))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            self.brand_logo = ImageTk.PhotoImage(image)
            tk.Label(parent, image=self.brand_logo, bg="#ffffff", bd=0).pack(side="left")
        except Exception:
            tk.Label(parent, text="CIVICON", bg="#ffffff", fg="#102b3a",
                     font=("Segoe UI", 21, "bold")).pack(side="left")

    def _load_civicon_app_icon(self, parent):
        try:
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
            source = Image.open(base / "assets" / "CiviconLogoTransparent.png").convert("RGBA")
            side = min(source.height, source.width)
            mark = source.crop((0, 0, side, side)).resize((40, 40), Image.Resampling.LANCZOS)
            self.app_icon = ImageTk.PhotoImage(mark)
            tk.Label(parent, image=self.app_icon, bg="#ffffff", bd=0).pack(side="right")
            self.root.iconphoto(True, self.app_icon)
        except Exception:
            pass

    def import_svg_to_editor(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="Import GIS SVG",
            filetypes=[("SVG files", "*.svg"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            root = ET.parse(path).getroot()
            crs_text = root.attrib.get("data-crs-wkt") or root.attrib.get("data-crs") or "EPSG:4326"
            records = []
            for node in root.iter():
                geometry_text = node.attrib.get("data-geometry-wkt")
                if not geometry_text:
                    continue
                row = json.loads(node.attrib.get("data-attributes", "{}"))
                shape_id = node.attrib.get("id")
                if "Location Code" not in row and shape_id:
                    row["Location Code"] = shape_id
                row["geometry"] = shapely_wkt.loads(geometry_text)
                records.append(row)
            if not records:
                raise ValueError("This SVG does not contain embedded GIS geometry. Import SVG files previously exported by GIS and SVG Tool.")
            self.gdf = gpd.GeoDataFrame(records, geometry="geometry", crs=crs_text)
            self.source = path
            self.file_label.config(text=path)
            self.output_var.set(str(Path(path).with_suffix("")))
            self.layers = ["SVG shapes"]
            self.layer_combo["values"] = self.layers
            self.layer_combo.current(0)
            fields = [str(column) for column in self.gdf.columns if column != self.gdf.geometry.name]
            if not fields:
                raise ValueError("The SVG contains no shape attributes to use as IDs.")
            self.field_combo["values"] = fields
            preferred = next((i for i, field in enumerate(fields)
                              if field.strip().casefold() == "location code"), 0)
            self.field_combo.current(preferred)
            self.status.config(text=f"{len(self.gdf):,} SVG shapes loaded | {len(fields)} attributes")
        except Exception as exc:
            self.gdf = None
            messagebox.showerror("Could not import SVG", self.error_message(exc), parent=self.root)

    def open_map_editor(self):
        """Open the map editor with the loaded layer or an empty editable layer."""
        MapEditor(self.root, self.gdf, self.source, self.output_base_path())

    def export_geojson(self):
        """Export the currently selected layer as a GeoJSON/JSON file."""
        if self.gdf is None:
            messagebox.showwarning("No data", "Choose a GIS file and load a layer first.")
            return
        base = self.output_base_path()
        if not base:
            messagebox.showwarning("Choose output", "Enter an output folder and filename first.")
            return
        path = base + ".geojson"
        try:
            export_gdf = self.gdf.copy()
            # Export all source attributes unchanged; no particular field name is required.
            # GeoJSON is most interoperable in WGS84 longitude/latitude.
            if export_gdf.crs is not None:
                export_gdf = export_gdf.to_crs("EPSG:4326")
            export_gdf.to_file(path, driver="GeoJSON", index=False)
            self.status.config(text=f"Exported {len(export_gdf):,} features to GeoJSON")
            messagebox.showinfo(
                "Export finished",
                f"GeoJSON saved to:\n{path}\n\nFeatures exported: {len(export_gdf):,}"
                "\nAll source attribute fields have been retained."
                "\nCoordinate system: EPSG:4326 (WGS84) when the source CRS is known.",
            )
        except Exception as e:
            messagebox.showerror("GeoJSON export failed", self.error_message(e))


    def export_gdb(self):
        """Export the selected layer to a new File Geodatabase."""
        if self.gdf is None:
            messagebox.showwarning("No data", "Choose a GIS file and load a layer first.", parent=self.root)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Export File Geodatabase",
            initialfile="exported_layer.gdb", defaultextension=".gdb",
            filetypes=[("File Geodatabase", "*.gdb")],
        )
        if not path:
            return
        if not path.lower().endswith(".gdb"):
            path += ".gdb"
        try:
            self.gdf.to_file(path, layer=Path(path).stem, driver="OpenFileGDB", index=False)
            self.status.config(text=f"Exported {len(self.gdf):,} features to File Geodatabase")
            messagebox.showinfo("Export finished",
                f"File Geodatabase saved to:\n{path}\n\nFeatures exported: {len(self.gdf):,}",
                parent=self.root)
        except Exception as exc:
            messagebox.showerror("File Geodatabase export failed",
                f"{self.error_message(exc)}\n\nThe GDAL build must include write support for OpenFileGDB.",
                parent=self.root)

    def convert(self):
        if self.gdf is None:
            messagebox.showwarning("No data", "Choose a GIS file and load a layer first.")
            return
        base, field = self.output_base_path(), self.field_var.get()
        if not base:
            messagebox.showwarning("Choose output", "Enter an output folder and filename first.")
            return
        output = base + ".svg"
        if not field:
            messagebox.showwarning("Missing property", "Choose the property to use for shape IDs.")
            return
        try:
            features, points = [], []
            for _, row in self.gdf.iterrows():
                geom = row.geometry
                features.append((row, geom))
                points.extend(self.coords(geom))
            if not points:
                raise ValueError("No supported geometry coordinates were found.")
            xs, ys = zip(*points)
            minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
            dx, dy = max(maxx - minx, 1e-12), max(maxy - miny, 1e-12)
            canvas, margin = 1000.0, 20.0
            scale = min((canvas - 2 * margin) / dx, (canvas - 2 * margin) / dy)
            ox, oy = (canvas - dx * scale) / 2, (canvas - dy * scale) / 2
            tx = lambda x: ox + (x - minx) * scale
            ty = lambda y: canvas - (oy + (y - miny) * scale)
            used, elements = set(), []
            for index, (row, geom) in enumerate(features, 1):
                original = row[field]
                base = self.safe_id(original, index)
                element_id, suffix = base, 2
                if self.unique_var.get():
                    while element_id in used:
                        element_id, suffix = f"{base}_{suffix}", suffix + 1
                elif element_id in used:
                    raise ValueError(f"Duplicate SVG id '{element_id}'. Enable duplicate handling or choose a unique field.")
                used.add(element_id)
                markup = self.geometry_markup(geom, tx, ty)
                if markup:
                    meta = f' data-name="{html.escape(str(original), quote=True)}"' if self.metadata_var.get() else ""
                    attributes = {}
                    for column in self.gdf.columns:
                        if column == self.gdf.geometry.name:
                            continue
                        value = row[column]
                        if pd.isna(value):
                            value = None
                        elif hasattr(value, "item"):
                            value = value.item()
                        attributes[str(column)] = value
                    metadata = (
                        f' data-geometry-wkt="{html.escape(geom.wkt, quote=True)}"'
                        f' data-attributes="{html.escape(json.dumps(attributes, default=str), quote=True)}"'
                    )
                    elements.append(f'    <g id="{html.escape(element_id, quote=True)}"{meta}{metadata}>{markup}</g>')
            crs_wkt = html.escape(self.gdf.crs.to_wkt() if self.gdf.crs is not None else "EPSG:4326", quote=True)
            svg = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                   f'<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="1000" viewBox="0 0 1000 1000" data-crs-wkt="{crs_wkt}">\n'
                   '  <title>GIS layer converted to SVG</title>\n'
                   '  <g fill="#d9e7f5" stroke="#23415f" stroke-width="1" stroke-linejoin="round" stroke-linecap="round">\n'
                   + "\n".join(elements) + '\n  </g>\n</svg>\n')
            Path(output).write_text(svg, encoding="utf-8")
            self.status.config(text=f"Exported {len(elements):,} shapes")
            messagebox.showinfo("Finished", f"SVG saved to:\n{output}\n\nShapes exported: {len(elements):,}")
        except Exception as e:
            messagebox.showerror("Conversion failed", self.error_message(e))


if __name__ == "__main__":
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    GIS2SVG(root)
    root.mainloop()
