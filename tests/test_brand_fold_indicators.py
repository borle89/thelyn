"""Branded accordion indicators reuse the actual mark geometry."""
from unittest import TestCase
from homelab_commander import web_brand, web_shell

class BrandFoldIndicatorTest(TestCase):
    def test_original_polygons_proportions_and_orientation(self):
        for expanded, index in [(False, 4), (True, 1)]:
            _, points = web_brand.POLYGONS[index]
            xs,ys=zip(*points)
            w,h=max(xs)-min(xs),max(ys)-min(ys)
            polygon,ratio=web_brand.fold_geometry(expanded)
            self.assertEqual(ratio,f"{w} / {h}")
            expected=", ".join(f"{(x-min(xs))/w*100:.6g}% {(y-min(ys))/h*100:.6g}%" for x,y in points)
            self.assertEqual(polygon,f"polygon({expected})")
            self.assertIn(polygon,web_shell.STYLE_OVERHAUL)
        css=web_shell.STYLE_OVERHAUL
        self.assertIn("details[open] > summary::after",css)
        self.assertIn("var(--thelyn-fold-up)",css)
        self.assertIn("var(--thelyn-fold-down)",css)
        self.assertIn(web_brand.DARK_INK,css)
        self.assertIn(web_brand.DARK_ACCENT,css)
