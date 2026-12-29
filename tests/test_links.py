"""Not walking into the decoy maze, and noticing content that came out of one."""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, Iterator, List

import pytest

from scraper.links import (
    Link,
    TopicGuard,
    dedupe,
    looks_like_maze,
    safe_links,
    tokens,
)

from .conftest import Interloper


def alpha_word(index: int) -> str:
    """A distinct all-letters word for *index*. The tokeniser ignores digits."""
    return "term" + "".join("abcdefghij"[int(digit)] for digit in str(index))


class ForeignNode:
    """An anchor from a parser that is not BeautifulSoup.

    Answers `href` and raises on everything else, which is the shape of the failure
    the guards in `links` exist for: a node the caller supplied that does not have
    BeautifulSoup's surface.
    """

    parent = None

    def __init__(self, href: str = "") -> None:
        self._href = href

    def get(self, name: str) -> Any:
        if name == "href":
            return self._href
        raise TypeError("unsupported attribute lookup")

    def has_attr(self, name: str) -> bool:
        raise TypeError("unsupported attribute lookup")

    def get_text(self, strip: bool = False) -> str:
        raise TypeError("unsupported text extraction")

    @property
    def children(self) -> Iterator[Any]:
        raise TypeError("unsupported traversal")


class ForeignTree:
    def __init__(self, nodes: List[ForeignNode]) -> None:
        self._nodes = nodes

    def find_all(self, name: str) -> List[ForeignNode]:
        return self._nodes


PAGE = """
<html><body>
  <nav><a href="/chapters/1">Chapter 1</a></nav>
  <a href="/chapters/2">Chapter 2</a>

  <!-- everything below is invisible to a person -->
  <a href="/maze/a" rel="nofollow">bait</a>
  <a href="/maze/b" style="display:none">bait</a>
  <a href="/maze/c" style="visibility: hidden">bait</a>
  <a href="/maze/d" style="opacity:0">bait</a>
  <a href="/maze/e" aria-hidden="true">bait</a>
  <a href="/maze/f" hidden>bait</a>
  <a href="/maze/g" style="position:absolute; left:-9999px">bait</a>
  <div style="display:none"><a href="/maze/h">bait</a></div>
  <a href="/maze/i"></a>

  <a href="#top">anchor</a>
  <a href="javascript:void(0)">script</a>
  <a href="mailto:x@y.z">mail</a>
  <a href="https://other.test/off">off-site</a>
  <a href="/cover"><img src="/c.jpg"></a>
  <a href="/labelled" title="Read more"></a>
</body></html>
"""

BASE = "https://example.com/index.html"


class TestOnlyWhatAPersonCouldClick:
    def test_the_visible_links_come_through(self):
        urls = [link.url for link in safe_links(PAGE, BASE)]
        assert "https://example.com/chapters/1" in urls
        assert "https://example.com/chapters/2" in urls

    def test_no_decoy_link_survives(self):
        urls = [link.url for link in safe_links(PAGE, BASE)]
        assert not [url for url in urls if "/maze/" in url]

    def test_each_rejection_can_be_explained(self):
        rejected = {
            link.url.rsplit("/", 1)[-1]: link.rejected
            for link in safe_links(PAGE, BASE, include_rejected=True)
            if link.rejected
        }
        assert rejected["a"] == "rel=nofollow"
        assert "inline style" in rejected["b"]
        assert "inline style" in rejected["c"]
        assert "inline style" in rejected["d"]
        assert rejected["e"] == "aria-hidden"
        assert rejected["f"] == "hidden attribute"
        assert "off-screen" in rejected["g"]
        assert "inside an element" in rejected["h"]
        assert rejected["i"] == "nothing rendered"

    def test_an_image_link_is_clickable_even_with_no_text(self):
        urls = [link.url for link in safe_links(PAGE, BASE)]
        assert "https://example.com/cover" in urls

    def test_a_labelled_empty_link_is_clickable(self):
        urls = [link.url for link in safe_links(PAGE, BASE)]
        assert "https://example.com/labelled" in urls

    def test_non_navigational_hrefs_are_skipped_entirely(self):
        urls = [link.url for link in safe_links(PAGE, BASE, include_rejected=True)]
        assert not [url for url in urls if url.startswith(("mailto:", "javascript:"))]

    def test_a_fragment_only_link_is_not_a_page(self):
        urls = [link.url for link in safe_links(PAGE, BASE, include_rejected=True)]
        assert BASE not in urls

    def test_leaving_the_site_is_dropped_by_default(self):
        # A crawl that wanders off the origin loses the accumulated standing that
        # made it work.
        urls = [link.url for link in safe_links(PAGE, BASE)]
        assert "https://other.test/off" not in urls

    def test_off_site_links_can_be_asked_for(self):
        urls = [link.url for link in safe_links(PAGE, BASE, same_host=False)]
        assert "https://other.test/off" in urls

    def test_an_icon_font_link_is_clickable(self):
        """Found live: a home link marked up as `<i class="fas fa-home">`.

        Icon fonts are how a large share of real navigation is written, and treating
        them as invisible silently drops menus, pagination and home links — the
        failure direction that actually costs content.
        """
        html = '<a href="/home" class="home"><i class="fas fa-home"></i></a>'
        assert [link.url for link in safe_links(html, BASE)] == ["https://example.com/home"]

    def test_a_url_reachable_by_any_anchor_is_followable(self):
        """Found live: a card is an empty overlay anchor *plus* a text anchor.

        The overlay comes first in the markup, so keeping the first verdict per URL
        rejected the page even though a perfectly visible text link existed.
        """
        html = (
            '<a class="overlay" href="/novel/x"></a>'
            '<a class="title" href="/novel/x">The Novel Title</a>'
        )
        kept = safe_links(html, BASE)
        assert [link.url for link in kept] == ["https://example.com/novel/x"]
        assert kept[0].text == "The Novel Title", "the informative anchor should win"

    def test_a_url_only_reachable_by_a_decoy_anchor_stays_rejected(self):
        # The rescue must not work the other way round.
        html = (
            '<a href="/maze/1" rel="nofollow">bait</a><a href="/maze/1" style="display:none">x</a>'
        )
        assert safe_links(html, BASE) == []

    def test_a_truly_empty_anchor_is_still_dropped(self):
        assert safe_links('<a href="/nothing"></a>', BASE) == []

    def test_duplicates_collapse(self):
        html = '<a href="/x">one</a><a href="/x#frag">two</a><a href="/x">three</a>'
        assert len(safe_links(html, BASE)) == 1

    def test_relative_hrefs_resolve_against_the_base(self):
        assert safe_links('<a href="page.html">x</a>', BASE)[0].url == (
            "https://example.com/page.html"
        )

    def test_no_base_still_works(self):
        assert safe_links('<a href="https://example.com/x">x</a>')[0].url == "https://example.com/x"

    def test_a_soup_wrapper_is_accepted_too(self):
        from scraper import PageSoup

        soup = PageSoup.create(PAGE)
        assert safe_links(soup, BASE)
        assert safe_links(soup.select_one("nav"), BASE)

    def test_a_page_with_no_anchors_is_not_an_error(self):
        assert safe_links("<html><body><p>nothing</p></body></html>", BASE) == []

    def test_something_that_is_not_a_document_yields_nothing(self):
        # `safe_links` takes whatever the caller has to hand, and a caller who passes
        # the wrong thing gets an empty frontier rather than an AttributeError from
        # three frames down.
        assert safe_links(object(), BASE) == []
        assert safe_links(["https://example.com/a"], BASE) == []

    def test_the_ancestor_walk_stops_before_the_document_root(self):
        # A decoy container sits next to its links; walking to the root for every
        # anchor on a large page is wasted work.
        deep = "<div>" * 8 + '<a href="/chapters/9">Chapter 9</a>' + "</div>" * 8
        assert [link.url for link in safe_links(deep, BASE)] == ["https://example.com/chapters/9"]

    def test_a_node_that_is_not_beautifulsoup_costs_one_link_not_the_page(self):
        """Every attribute read on a node is guarded, and this is why.

        A foreign node — an lxml element, a custom parser's tag — raises on the reads
        BeautifulSoup answers. One that does must be rejected as unreadable, not
        propagate out of link extraction and abort the crawl frontier.
        """
        found = safe_links(ForeignTree([ForeignNode("/maze/a")]), BASE, include_rejected=True)
        assert [link.rejected for link in found] == ["nothing rendered"]


def test_a_link_knows_whether_it_is_followable():
    assert Link(url="https://x/").followable
    assert not Link(url="https://x/", rejected="rel=nofollow").followable


class TestTopicGuard:
    """The backstop for the trap that returns no error.

    Decoy pages are generated to read as plausible prose, so structure will not
    give them away — but they are not *about* what the site is about.
    """

    def test_it_says_nothing_until_it_has_seen_enough(self):
        # A guard that fires on page two of a crawl is a guard that gets turned off.
        guard = TopicGuard(min_samples=3)
        guard.learn("novels chapters translation fantasy")
        assert not guard.ready
        assert guard.suspect("entirely unrelated financial derivatives quarterly") is None

    def test_on_topic_pages_pass(self):
        guard = TopicGuard(min_samples=2)
        for _ in range(3):
            guard.learn("chapter translation novel protagonist cultivation sect elder")
        assert guard.suspect("the protagonist entered the sect and met the elder") is None

    def test_a_page_of_prose_is_not_judged_by_what_a_chapter_list_taught(self):
        """Found live: a real first chapter was called a decoy at 22% overlap.

        All that had been read of the site was a book's page and four pages of its
        chapter list, which hold fewer different words than one chapter does.
        """
        guard = TopicGuard()
        for page in range(5):
            guard.learn(" ".join(f"chapter {alpha_word(page * 100 + n)}" for n in range(100)))
        prose = " ".join(alpha_word(5000 + n) for n in range(550))
        assert guard.samples == 5
        assert not guard.ready
        assert guard.suspect(prose) is None

        # The chapter is learned in its turn, and with it there is enough to judge by.
        guard.learn(prose)
        assert guard.ready
        assert guard.suspect("quarterly amortisation schedules reconciled") is not None

    def test_a_guard_that_keeps_few_words_does_not_wait_for_more_than_it_keeps(self):
        guard = TopicGuard(min_samples=1, vocabulary_size=3)
        guard.learn("chapter cultivation sect")
        assert guard.ready

    def test_a_page_about_something_else_is_flagged(self):
        guard = TopicGuard(min_samples=2, threshold=0.3, min_vocabulary=0)
        for _ in range(3):
            guard.learn("chapter translation novel protagonist cultivation sect elder")
        reason = guard.suspect(
            "quarterly amortisation schedules reconciled against depreciating "
            "municipal bond covenants and actuarial tables"
        )
        assert reason is not None
        assert "overlap" in reason

    def test_an_empty_page_is_not_an_accusation(self):
        guard = TopicGuard(min_samples=1)
        guard.learn("chapter novel")
        assert guard.suspect("") is None

    def test_a_page_with_no_content_words_teaches_nothing(self):
        # Otherwise a run of empty or boilerplate-only pages walks the guard up to
        # `min_samples` on a vocabulary it never actually learned, and the first real
        # page reads as off-topic.
        guard = TopicGuard(min_samples=1)
        guard.learn("")
        guard.learn("the and of to")
        assert guard.samples == 0
        assert not guard.ready

    def test_the_vocabulary_is_bounded(self):
        # Words are alphabetic on purpose: the tokeniser drops digits, so a corpus of
        # `word0001`-style terms collapses to one entry and never reaches the cap.
        guard = TopicGuard(vocabulary_size=20, min_samples=1)
        for index in range(200):
            guard.learn(f"{alpha_word(index)} filler filler")
        assert len(guard.snapshot()["counts"]) <= 20

    def test_capping_keeps_the_words_the_site_actually_uses(self):
        # A few decoy pages must not be able to dilute a learned vocabulary; the cap
        # drops the long tail, which is where their vocabulary is.
        guard = TopicGuard(vocabulary_size=3, min_samples=1)
        for index in range(40):
            guard.learn(f"{alpha_word(index)} chapter cultivation sect")
        kept = guard.snapshot()["counts"]
        assert set(kept) == {"chapter", "cultivation", "sect"}

    def test_the_vocabulary_survives_the_process(self):
        guard = TopicGuard(min_samples=2, min_vocabulary=0)
        for _ in range(3):
            guard.learn("chapter translation novel protagonist")
        restored = TopicGuard.restore(guard.snapshot(), min_samples=2, min_vocabulary=0)
        assert restored.ready
        assert restored.samples == guard.samples

    def test_restoring_from_nothing_is_a_fresh_guard(self):
        assert TopicGuard.restore(None).samples == 0

    def test_a_corrupt_vocabulary_degrades_to_a_cold_guard(self):
        # The state comes off disk and a file written by another version may hold
        # anything. An unusable vocabulary means relearning, not raising on startup.
        restored = TopicGuard.restore({"samples": 9, "counts": "not a mapping"})
        assert restored.snapshot()["counts"] == {}

    @pytest.mark.parametrize(
        "read",
        [
            lambda guard: guard.suspect("chapter novel"),
            lambda guard: guard.snapshot(),
            lambda guard: guard.learn("another chapter"),
        ],
        ids=["judging", "saving", "learning"],
    )
    def test_a_page_learned_meanwhile_does_not_break_the_reading_of_another(
        self, read: Callable[[TopicGuard], Any]
    ):
        # One guard serves every request to a site. The words were counted while another
        # thread added to them, so a page that had arrived safely left `get()` as
        # "dictionary changed size during iteration".
        guard = TopicGuard(min_samples=1, min_vocabulary=0, vocabulary_size=2)
        guard.learn("chapter novel sect elder")
        other = Interloper(lambda: guard.learn("protagonist cultivation"))

        class Words(Counter):
            def items(self) -> Any:
                for item in super().items():
                    yield item
                    other()

        guard._counts = Words(guard._counts)
        read(guard)
        other.finish()
        assert guard.samples >= 2


def test_tokens_drop_stopwords_and_short_words():
    found = tokens("The protagonist WENT into that cave")
    assert "protagonist" in found
    assert "that" not in found
    assert "the" not in found


class TestMazeShape:
    def test_generated_paths_share_a_shape(self):
        # A maze is produced, not authored, so its URLs are uniform in a way a real
        # site's are not.
        urls = [f"https://example.com/gen/{i:04d}/page" for i in range(20)]
        assert looks_like_maze(urls)

    def test_a_real_sites_urls_are_not_uniform(self):
        urls = [
            "https://example.com/novel/the-long-title",
            "https://example.com/about",
            "https://example.com/novel/the-long-title/chapter-1",
            "https://example.com/tags/fantasy/page/2",
            "https://example.com/x",
            "https://example.com/a/b/c/d/e",
            "https://example.com/contact-us-today",
            "https://example.com/faq",
            "https://example.com/browse/completed/rating",
        ]
        assert not looks_like_maze(urls)

    def test_a_handful_of_urls_proves_nothing(self):
        assert not looks_like_maze(["https://example.com/gen/1/page"])


def test_dedupe_keeps_order_and_ignores_fragments():
    assert dedupe(["https://x/a", "https://x/a#1", "https://x/b", "https://x/a"]) == [
        "https://x/a",
        "https://x/b",
    ]
