"""Slide-space positions and conservative visibility checks in actual paint order."""

from __future__ import annotations

from typing import Any, Callable

from pptx.oxml.ns import qn
from pptx.shapes.group import GroupShape
from pptx.shapes.picture import Picture
from pptx.slide import Slide

Box = tuple[float, float, float, float]


class SlidePictures:
    def __init__(self, slide: Slide, width: int | None, height: int | None, slide_box: Callable):
        from unstructured.partition.pptx import _group_transform

        self.width, self.height = width, height
        self.paint_order: list[Box | None] = []
        self.pictures: dict[Any, tuple[int, Box | None]] = {}
        self.uncertain = (
            slide.element.get("show") in ("0", "false")
            or bool(
                slide.element.xpath(
                    ".//p:timing | .//p:controls | .//*[local-name()='AlternateContent']"
                )
            )
            or bool(slide.slide_layout.element.xpath("./p:timing | .//p:controls"))
            or bool(slide.slide_layout.slide_master.element.xpath("./p:timing | .//p:controls"))
        )

        def visit(shapes: Any, trusted: bool) -> None:
            for shape in shapes:
                element = shape.element
                if isinstance(shape, GroupShape):
                    transform = _group_transform(element)
                    safe_group = (
                        transform is not None
                        and transform[2] > 0
                        and transform[3] > 0
                        and all(child.tag == qn("a:xfrm") for child in element.grpSpPr)
                        and not element.xpath(
                            "./p:nvGrpSpPr/p:cNvPr[@hidden and @hidden!='0' and @hidden!='false']"
                        )
                    )
                    visit(shape.shapes, trusted and safe_group)
                    continue
                box = self._bounds(shape, slide_box) if trusted else None
                if isinstance(shape, Picture):
                    self.pictures[element] = (len(self.paint_order), box)
                self.paint_order.append(box)

        root = slide.shapes._spTree
        root_properties = root.find(qn("p:grpSpPr"))
        visit(slide.shapes, root_properties is not None and not len(root_properties))

    @staticmethod
    def _bounds(shape: Any, slide_box: Callable) -> Box | None:
        if shape.element.xpath(
            ".//a:effectLst | .//a:effectDag | .//a:scene3d | .//a:sp3d | .//a:ln"
            " | .//a:lnRef[@idx!='0'] | .//a:effectRef[@idx!='0']"
        ):
            return None
        if shape.has_text_frame:
            body = shape.element.find(qn("p:txBody"))
            if body is None:
                return None
            if body.xpath(".//a:t[string-length(.) > 0] | .//a:fld | .//a:buChar | .//a:buAutoNum"):
                bounds = body.find(qn("a:bodyPr"))
                if (
                    bounds is None
                    or bounds.get("vertOverflow") != "clip"
                    or bounds.get("horzOverflow") != "clip"
                    or bounds.find(qn("a:spAutoFit")) is not None
                ):
                    return None
        if shape.element.xpath(".//a:xfrm[@rot and @rot!='0']"):
            return None
        try:
            left, top, width, height = slide_box(shape)
            if None in (left, top, width, height) or width <= 0 or height <= 0:
                return None
            return left, top, left + width, top + height
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            return None

    def position(self, picture: Picture) -> tuple[Box | None, bool]:
        index, box = self.pictures[picture.element]
        if self.uncertain or box is None or not self.width or not self.height:
            return box, False
        left, top, right, bottom = box
        if left < 0 or top < 0 or right > self.width or bottom > self.height:
            return box, False
        for offset in range(index + 1, len(self.paint_order)):
            other = self.paint_order[offset]
            if other is None or (
                left < other[2] and right > other[0] and top < other[3] and bottom > other[1]
            ):
                return box, False
        return box, True
