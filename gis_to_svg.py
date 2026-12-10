import html
import re
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import geopandas as gpd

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
        root.title("GIS to SVG Converter")
        root.geometry("760x600")
        root.minsize(680, 520)
        self.source = None
        self.gdf = None
        self.build_ui()

    def build_ui(self):
        main = ttk.Frame(self.root, padding=18)
        main.pack(fill="both", expand=True)
        ttk.Label(main, text="GIS to SVG Converter", font=("Segoe UI", 20, "bold")).pack(anchor="w")
        ttk.Label(main, text="Convert GeoJSON or File Geodatabase layers to SVG, using a property you choose for each shape's ID.", wraplength=700).pack(anchor="w", pady=(4, 16))
        f = ttk.LabelFrame(main, text="1. Input", padding=12)
        f.pack(fill="x", pady=5)
        self.file_label = ttk.Label(f, text="No input selected", wraplength=510)
        self.file_label.pack(side="top", anchor="w", fill="x", expand=True, pady=(0, 8))
        buttons = ttk.Frame(f)
        buttons.pack(side="top", anchor="w", fill="x")
        ttk.Button(buttons, text="Choose GeoJSON file…", command=self.choose_geojson).pack(side="left")
        ttk.Button(buttons, text="Choose .gdb folder…", command=self.choose_gdb).pack(side="left", padx=(8, 0))
        l = ttk.LabelFrame(main, text="2. Layer", padding=12)
        l.pack(fill="x", pady=5)
        self.layer_var = tk.StringVar()
        self.layer_combo = ttk.Combobox(l, textvariable=self.layer_var, state="readonly")
        self.layer_combo.pack(fill="x")
        self.layer_combo.bind("<<ComboboxSelected>>", self.load_layer)
        p = ttk.LabelFrame(main, text="3. Shape naming", padding=12)
        p.pack(fill="x", pady=5)
        ttk.Label(p, text="Use this attribute value as the SVG element id:").pack(anchor="w")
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
        ttk.Entry(o, textvariable=self.output_var).pack(side="left", fill="x", expand=True)
        ttk.Button(o, text="Browse…", command=self.choose_output).pack(side="right", padx=(8, 0))
        bottom = ttk.Frame(main)
        bottom.pack(fill="x", pady=(14, 4))
        ttk.Button(bottom, text="Convert to SVG", command=self.convert).pack(side="left")
        ttk.Button(bottom, text="Export layer to GeoJSON / JSON…", command=self.export_geojson).pack(side="left", padx=(8, 0))
        self.status = ttk.Label(bottom, text="Ready", foreground="#555")
        self.status.pack(side="left", padx=12)
        ttk.Label(main, text="Supports points, lines, polygons and multi-geometries. For a .gdb layer with no CRS, AirportGrid2007 is assigned automatically (coordinates are not reprojected). GeoJSON CRS information is preserved.", wraplength=700, foreground="#555").pack(anchor="w", pady=(10, 0))

    def choose_output(self):
        """Let the user choose the destination SVG file."""
        initial = self.output_var.get().strip() or "output.svg"
        path = filedialog.asksaveasfilename(
            title="Save SVG as",
            defaultextension=".svg",
            initialfile=Path(initial).name,
            initialdir=str(Path(initial).parent) if Path(initial).parent.exists() else None,
            filetypes=[("SVG files", "*.svg"), ("All files", "*.*")],
        )
        if path:
            if not path.lower().endswith(".svg"):
                path += ".svg"
            self.output_var.set(path)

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
        self.output_var.set(str(src.with_suffix(".svg") if src.is_file() else src.parent / (src.stem + ".svg")))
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
        if not self.source:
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
            self.field_combo.current(0)
            self.status.config(text=f"{len(self.gdf):,} features loaded{crs_note}")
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

    def export_geojson(self):
        """Export the currently selected layer as a GeoJSON/JSON file."""
        if self.gdf is None:
            messagebox.showwarning("No data", "Choose a GIS file and load a layer first.")
            return
        source_name = Path(self.source).stem if self.source else "layer"
        path = filedialog.asksaveasfilename(
            title="Export layer to GeoJSON",
            defaultextension=".geojson",
            initialfile=f"{source_name}.geojson",
            filetypes=[("GeoJSON files", "*.geojson"), ("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        if Path(path).suffix.lower() not in {".geojson", ".json"}:
            path += ".geojson"
        try:
            export_gdf = self.gdf.copy()
            # Keep the Power BI join key explicit and consistently named.
            location_code_col = next(
                (col for col in export_gdf.columns
                 if str(col).strip().casefold() == "location code"),
                None,
            )
            if location_code_col is None:
                raise ValueError(
                    "This layer does not contain a 'Location Code' field. "
                    "Please check that you have selected the correct GDB layer."
                )
            if location_code_col != "Location Code":
                if "Location Code" in export_gdf.columns:
                    raise ValueError(
                        "The layer contains more than one field that could be "
                        "used as 'Location Code'. Please resolve the duplicate field names."
                    )
                export_gdf = export_gdf.rename(columns={location_code_col: "Location Code"})
            # Keep the original Location Code values and data type unchanged
            # so they can be matched to the corresponding CSV column.
            # GeoJSON is most interoperable in WGS84 longitude/latitude.
            if export_gdf.crs is not None:
                export_gdf = export_gdf.to_crs("EPSG:4326")
            export_gdf.to_file(path, driver="GeoJSON", index=False)
            self.status.config(text=f"Exported {len(export_gdf):,} features to GeoJSON")
            messagebox.showinfo(
                "Export finished",
                f"GeoJSON saved to:\n{path}\n\nFeatures exported: {len(export_gdf):,}"
                f"\nLocation Code property: included ({location_code_col})"
                "\nCoordinate system: EPSG:4326 (WGS84) when the source CRS is known.",
            )
        except Exception as e:
            messagebox.showerror("GeoJSON export failed", self.error_message(e))

    def convert(self):
        if self.gdf is None:
            messagebox.showwarning("No data", "Choose a GIS file and load a layer first.")
            return
        output, field = self.output_var.get().strip(), self.field_var.get()
        if not output.lower().endswith(".svg"):
            output += ".svg"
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
                    elements.append(f'    <g id="{html.escape(element_id, quote=True)}"{meta}>{markup}</g>')
            svg = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="1000" viewBox="0 0 1000 1000">\n'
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
