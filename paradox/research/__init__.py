"""Phase 3A deep web browsing, topic photo gathering, and magazine-grade PDF design."""

from paradox.research.browser import browse_page, deep_research_topic, find_chrome_executable
from paradox.research.images import gather_topic_images, search_wikimedia_images
from paradox.research.pdf_designer import render_magazine_html, render_pdf_from_html

__all__ = [
    "browse_page",
    "deep_research_topic",
    "find_chrome_executable",
    "gather_topic_images",
    "search_wikimedia_images",
    "render_magazine_html",
    "render_pdf_from_html",
]
