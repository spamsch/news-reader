"""Allowlist sanitizer for LLM-written dive HTML.

Deep dives are written by a model that has read arbitrary web pages, so the
HTML it returns is untrusted. Only the tags the prompt asks for survive, plus
the SVG subset needed for simple charts. No scripts, no event handlers, no
style attributes, only http(s) URLs.
"""
import nh3

HTML_TAGS = {
    "h2", "h3", "h4", "p", "ul", "ol", "li", "blockquote", "figure", "figcaption",
    "img", "a", "strong", "em", "b", "i", "code", "pre", "br", "hr",
    "table", "thead", "tbody", "tr", "th", "td", "sup", "sub", "small",
}
SVG_TAGS = {
    "svg", "g", "path", "rect", "line", "circle", "ellipse", "polyline", "polygon",
    "text", "tspan", "title", "desc", "defs", "marker", "linearGradient", "stop",
}
SVG_ATTRS = {
    "viewBox", "width", "height", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r",
    "rx", "ry", "d", "points", "fill", "stroke", "stroke-width", "stroke-dasharray",
    "stroke-linecap", "stroke-linejoin", "opacity", "fill-opacity", "stroke-opacity",
    "transform", "text-anchor", "dominant-baseline", "font-size", "font-weight",
    "font-family", "dx", "dy", "offset", "stop-color", "stop-opacity",
    "marker-end", "marker-start", "markerWidth", "markerHeight", "refX", "refY",
    "orient", "preserveAspectRatio", "xmlns", "id", "role", "aria-label",
}

# html5ever keeps SVG's camelCase names (viewBox, linearGradient), so the
# allowlists above spell them that way.
ATTRIBUTES = {tag: set(SVG_ATTRS) for tag in SVG_TAGS}
ATTRIBUTES.update({
    "a": {"href", "title"},
    "img": {"src", "alt", "width", "height", "loading", "referrerpolicy"},
    "th": {"colspan", "rowspan"},
    "td": {"colspan", "rowspan"},
})


def clean_html(html: str) -> str:
    return nh3.clean(
        html or "",
        tags=HTML_TAGS | SVG_TAGS,
        attributes=ATTRIBUTES,
        url_schemes={"http", "https"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )


def safe_url(url: str) -> str:
    """Return url if it is http(s), else an empty string (blocks javascript: etc.)."""
    url = (url or "").strip()
    return url if url.lower().startswith(("http://", "https://")) else ""
