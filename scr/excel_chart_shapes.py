"""Write native Excel chart drawings alongside openpyxl's chart parts."""

from datetime import datetime, timezone
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl.drawing.line import LineEndProperties, LineProperties
from openpyxl.packaging.manifest import Override
from openpyxl.packaging.relationship import Relationship, RelationshipList, get_rels_path
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.writer.excel import ExcelWriter
from openpyxl.xml.constants import CHART_NS, DRAWING_NS, REL_NS
from openpyxl.xml.functions import Element, SubElement, tostring

from chart_text import rich_text


CHART_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/chartDrawing"
CHART_DRAWING_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chartshapes+xml"


class ChartShapes:
    """Movable objects positioned in fractions of the full chart area."""

    def __init__(self):
        self.root = Element("userShapes", xmlns=CHART_NS)

    def _shape(self, name, bounds, *, connector):
        anchor = SubElement(self.root, "relSizeAnchor", xmlns=CHART_DRAWING_NS)
        for tag, (x, y) in zip(("from", "to"), bounds):
            point = SubElement(anchor, tag)
            SubElement(point, "x").text = str(x)
            SubElement(point, "y").text = str(y)
        element = SubElement(anchor, "cxnSp" if connector else "sp")
        properties = SubElement(element, "nvCxnSpPr" if connector else "nvSpPr")
        SubElement(properties, "cNvPr", id=str(len(self.root)), name=name)
        if connector:
            SubElement(properties, "cNvCxnSpPr")
        else:
            SubElement(properties, "cNvSpPr", txBox="1")
        shape_properties = SubElement(element, "spPr")
        geometry = SubElement(shape_properties, f"{{{DRAWING_NS}}}prstGeom",
                              prst="straightConnector1" if connector else "rect")
        SubElement(geometry, f"{{{DRAWING_NS}}}avLst")
        return element, shape_properties

    def add_arrow(self, name, x, y1, y2):
        top, bottom = sorted((y1, y2))
        _, properties = self._shape(name, ((x, top), (x, bottom)), connector=True)
        arrowhead = LineEndProperties(type="triangle", w="sm", len="sm")
        properties.append(LineProperties(solidFill="000000", w=12700,
                                         headEnd=arrowhead, tailEnd=arrowhead).to_tree())

    def add_label(self, name, text, layout, *, size):
        bounds = ((layout.x, layout.y), (layout.x + layout.w, layout.y + layout.h))
        shape, properties = self._shape(name, bounds, connector=False)
        fill = SubElement(properties, f"{{{DRAWING_NS}}}solidFill")
        SubElement(fill, f"{{{DRAWING_NS}}}srgbClr", val="FFFFFF")
        properties.append(LineProperties(solidFill="000000", w=12700).to_tree())
        body = rich_text(text, size=size, bold=True, centered=True)
        body.bodyPr.anchor = "ctr"
        body.bodyPr.lIns = body.bodyPr.rIns = 35000
        body.bodyPr.tIns = body.bodyPr.bIns = 25000
        shape.append(body.to_tree("txBody"))


class _ChartShapesWriter(ExcelWriter):
    def _write_charts(self):
        if len(self._charts) != len(set(self._charts)):
            raise InvalidFileException("The same chart cannot be used in more than one worksheet")
        for chart in self._charts:
            chart_xml = chart._write()
            shapes = getattr(chart, "chart_shapes", None)
            if shapes is not None:
                self._write_chart_shapes(chart, chart_xml, shapes)
            self._archive.writestr(chart.path[1:], tostring(chart_xml))
            self.manifest.append(chart)

    def _write_chart_shapes(self, chart, chart_xml, shapes):
        filename = f"chartShapes{chart._id}.xml"
        drawing_path = f"/xl/drawings/{filename}"
        relation = Relationship(Id="rId1", type="chartUserShapes", Target=f"../drawings/{filename}")
        SubElement(chart_xml, "userShapes", {f"{{{REL_NS}}}id": relation.Id})
        relationships = RelationshipList([relation])
        self._archive.writestr(get_rels_path(chart.path[1:]), tostring(relationships.to_tree()))
        self._archive.writestr(drawing_path[1:], tostring(shapes.root))
        self.manifest.Override.append(Override(PartName=drawing_path, ContentType=CHART_DRAWING_TYPE))


def save_workbook_with_chart_shapes(book, filename):
    """Save the result workbook and chart drawings in one ZIP pass."""
    book.properties.modified = datetime.now(timezone.utc).replace(tzinfo=None)
    with ZipFile(filename, "w", ZIP_DEFLATED, allowZip64=True) as archive:
        _ChartShapesWriter(book, archive).write_data()
