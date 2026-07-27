from __future__ import annotations

from pathlib import Path

from jobhunt.publish import (
    README_NAME,
    available,
    missing_html,
    publish,
    render_index,
    unpublish,
)


def digests(tmp_path: Path, *dates: str, html: bool = True) -> Path:
    """A digest directory holding the given dates."""
    digest_dir = tmp_path / "digests"
    digest_dir.mkdir(parents=True, exist_ok=True)
    for stamp in dates:
        (digest_dir / f"{stamp}.md").write_text(f"# Job Digest — {stamp}", encoding="utf-8")
        if html:
            (digest_dir / f"{stamp}.html").write_text(
                f"<!doctype html><title>{stamp}</title><p>digest body</p>", encoding="utf-8"
            )
    return digest_dir


# ---- discovery of what can be published ------------------------------------


def test_available_is_newest_first(tmp_path: Path) -> None:
    digest_dir = digests(tmp_path, "2026-07-20", "2026-07-27", "2026-07-24")
    assert [d.isoformat() for d in available(digest_dir)] == [
        "2026-07-27",
        "2026-07-24",
        "2026-07-20",
    ]


def test_available_on_a_missing_directory(tmp_path: Path) -> None:
    assert available(tmp_path / "nope") == []


def test_non_digest_files_are_ignored(tmp_path: Path) -> None:
    """Only dated files are ours; anything else in the directory is left alone."""
    digest_dir = digests(tmp_path, "2026-07-27")
    (digest_dir / "notes.html").write_text("not a digest", encoding="utf-8")
    assert [d.isoformat() for d in available(digest_dir)] == ["2026-07-27"]


def test_markdown_only_digests_are_reported_not_published(tmp_path: Path) -> None:
    digest_dir = digests(tmp_path, "2026-07-27", html=False)
    assert available(digest_dir) == []
    assert missing_html(digest_dir) == ["2026-07-27"]


# ---- publishing ------------------------------------------------------------


def test_publish_copies_digests_and_writes_an_index(tmp_path: Path) -> None:
    digest_dir = digests(tmp_path, "2026-07-24", "2026-07-27")
    site = tmp_path / "site"

    result = publish(digest_dir, site)

    assert result.count == 2
    assert (site / "2026-07-27.html").read_text(encoding="utf-8") == (
        digest_dir / "2026-07-27.html"
    ).read_text(encoding="utf-8")
    assert result.index == site / "index.html"

    index = (site / "index.html").read_text(encoding="utf-8")
    assert "2026-07-27.html" in index
    assert "2026-07-24.html" in index
    assert "27 July 2026" in index


def test_publish_marks_the_directory_as_generated(tmp_path: Path) -> None:
    """A stray directory of HTML in a repo needs to say where it came from."""
    site = tmp_path / "site"
    publish(digests(tmp_path, "2026-07-27"), site)

    readme = (site / README_NAME).read_text(encoding="utf-8")
    assert "do not edit by hand" in readme
    assert "jobhunt unpublish" in readme


def test_publish_reports_digests_it_could_not_publish(tmp_path: Path) -> None:
    digest_dir = digests(tmp_path, "2026-07-27")
    digests(tmp_path, "2026-07-20", html=False)

    result = publish(digest_dir, tmp_path / "site")

    assert result.count == 1
    assert result.skipped == ["2026-07-20"]


def test_publish_respects_a_limit(tmp_path: Path) -> None:
    digest_dir = digests(tmp_path, "2026-07-20", "2026-07-24", "2026-07-27")
    site = tmp_path / "site"

    result = publish(digest_dir, site, limit=2)

    assert result.count == 2
    assert (site / "2026-07-27.html").exists()
    assert not (site / "2026-07-20.html").exists()
    assert "2026-07-20" not in (site / "index.html").read_text(encoding="utf-8")


def test_publish_with_nothing_to_publish_writes_no_directory(tmp_path: Path) -> None:
    site = tmp_path / "site"
    result = publish(tmp_path / "digests", site)

    assert result.count == 0
    assert result.index is None
    assert not site.exists()


def test_republishing_overwrites_rather_than_accumulating(tmp_path: Path) -> None:
    digest_dir = digests(tmp_path, "2026-07-27")
    site = tmp_path / "site"
    publish(digest_dir, site)

    (digest_dir / "2026-07-27.html").write_text("<p>revised</p>", encoding="utf-8")
    publish(digest_dir, site)

    assert (site / "2026-07-27.html").read_text(encoding="utf-8") == "<p>revised</p>"
    assert len(list(site.glob("*.html"))) == 2  # the digest and the index


# ---- unpublishing ----------------------------------------------------------


def test_unpublish_removes_everything_it_wrote(tmp_path: Path) -> None:
    site = tmp_path / "site"
    publish(digests(tmp_path, "2026-07-24", "2026-07-27"), site)

    removed = unpublish(site)

    assert removed == 4  # two digests, the index, the README
    assert list(site.glob("*.html")) == []
    assert not (site / README_NAME).exists()


def test_unpublish_leaves_files_it_did_not_write(tmp_path: Path) -> None:
    """A wildcard delete in a directory inside someone's site is not acceptable."""
    site = tmp_path / "site"
    publish(digests(tmp_path, "2026-07-27"), site)
    (site / "about.html").write_text("hand-written", encoding="utf-8")
    (site / "photo.png").write_bytes(b"\x89PNG")

    unpublish(site)

    assert (site / "about.html").exists()
    assert (site / "photo.png").exists()
    assert not (site / "2026-07-27.html").exists()


def test_unpublish_on_a_missing_directory(tmp_path: Path) -> None:
    assert unpublish(tmp_path / "nope") == 0


# ---- the index -------------------------------------------------------------


def test_index_names_the_most_recent_digest(tmp_path: Path) -> None:
    from datetime import date

    index = render_index([date(2026, 7, 27), date(2026, 7, 24)])
    assert "Most recent" in index
    assert "2 digests published" in index


def test_index_singular_for_one_digest() -> None:
    from datetime import date

    assert "1 digest published" in render_index([date(2026, 7, 27)])


def test_index_explains_the_est_marker() -> None:
    """The marker is meaningless to a reader who arrives without context."""
    from datetime import date

    assert "[est.]" in render_index([date(2026, 7, 27)])


def test_index_is_self_contained() -> None:
    """GitHub Pages serves it directly — no build step, no external assets."""
    from datetime import date

    index = render_index([date(2026, 7, 27)])
    assert index.startswith("<!doctype html>")
    assert "<style>" in index
    assert "src=" not in index
    assert 'rel="stylesheet"' not in index
