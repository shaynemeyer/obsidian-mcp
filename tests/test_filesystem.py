"""Filesystem backend: path safety, search, tags, and patching."""

from __future__ import annotations

import pytest

from obsidian_mcp.backends.filesystem import FilesystemBackend
from obsidian_mcp.config import Settings, VaultConfig
from obsidian_mcp.errors import InvalidPathError, NoteExistsError, NoteNotFoundError
from obsidian_mcp.models import PatchOperation, PatchTargetType


@pytest.fixture()
def vault(tmp_path):
    (tmp_path / "Projects").mkdir()
    (tmp_path / ".obsidian").mkdir()
    (tmp_path / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    (tmp_path / "Projects" / "NicheFinder.md").write_text(
        "---\ntags: [saas, active]\nstatus: building\n---\n"
        "# NicheFinder\n\n## Log\n\nInitial scoping with [[Prisma]]."
        "\n\n## Ideas\n\nRedis queue. ^queue-idea\n",
        encoding="utf-8",
    )
    (tmp_path / "Inbox.md").write_text("Random #idea about podman quadlets.\n", encoding="utf-8")
    (tmp_path / ".obsidian" / "ignored.md").write_text("should never appear\n", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def backend(vault):
    config = VaultConfig(name="test", path=vault)
    settings = Settings(vaults={"test": config}, default_vault="test")
    return FilesystemBackend(config, settings)


async def test_lists_markdown_and_skips_config_dirs(backend):
    entries = await backend.list_notes(recursive=True)
    paths = {entry.path for entry in entries}
    assert "Projects/NicheFinder.md" in paths
    assert "Inbox.md" in paths
    assert not any(path.startswith(".obsidian") for path in paths)


async def test_read_note_parses_frontmatter_tags_and_links(backend):
    note = await backend.read_note("Projects/NicheFinder.md")
    assert note.frontmatter["status"] == "building"
    assert set(note.tags) >= {"saas", "active"}
    assert note.links == ["Prisma"]


async def test_read_note_appends_md_extension(backend):
    note = await backend.read_note("Inbox")
    assert note.path == "Inbox.md"


async def test_missing_note_raises_actionable_error(backend):
    with pytest.raises(NoteNotFoundError) as exc:
        await backend.read_note("Nope.md")
    assert "obsidian_search_notes" in str(exc.value)


@pytest.mark.parametrize("bad", ["../../etc/passwd", "/etc/passwd", "Projects/../../outside.md"])
async def test_traversal_is_rejected(backend, bad):
    with pytest.raises(InvalidPathError):
        await backend.read_note(bad)


async def test_search_requires_all_terms_and_ranks_titles_first(backend):
    hits = await backend.search_notes("nichefinder redis", limit=10)
    assert [hit.path for hit in hits] == ["Projects/NicheFinder.md"]
    assert hits[0].context

    assert await backend.search_notes("nichefinder podman") == []


async def test_list_tags_counts_notes(backend):
    tags = await backend.list_tags()
    assert tags["saas"] == 1
    assert tags["idea"] == 1


async def test_append_creates_note_and_parent_folders(backend, vault):
    await backend.append_note("Areas/Garden/Tomatoes.md", "- staked the tomatoes")
    assert (vault / "Areas" / "Garden" / "Tomatoes.md").read_text() == "- staked the tomatoes\n"


async def test_patch_heading_appends_within_section(backend):
    await backend.patch_note(
        "Projects/NicheFinder.md", PatchTargetType.HEADING, "Log", "- 2026-08-16 shipped auth"
    )
    content = (await backend.read_note("Projects/NicheFinder.md")).content
    log_section = content.split("## Log")[1].split("## Ideas")[0]
    assert "shipped auth" in log_section
    assert "Redis queue" not in log_section


async def test_patch_block_reference(backend):
    await backend.patch_note(
        "Projects/NicheFinder.md", PatchTargetType.BLOCK, "queue-idea", "- BullMQ specifically"
    )
    content = (await backend.read_note("Projects/NicheFinder.md")).content
    assert "^queue-idea\n- BullMQ specifically" in content


async def test_patch_frontmatter_replace_and_append(backend):
    await backend.patch_note(
        "Projects/NicheFinder.md",
        PatchTargetType.FRONTMATTER,
        "status",
        "shipped",
        PatchOperation.REPLACE,
    )
    await backend.patch_note(
        "Projects/NicheFinder.md",
        PatchTargetType.FRONTMATTER,
        "tags",
        "[launched]",
        PatchOperation.APPEND,
    )
    note = await backend.read_note("Projects/NicheFinder.md")
    assert note.frontmatter["status"] == "shipped"
    assert note.frontmatter["tags"] == ["saas", "active", "launched"]
    assert "# NicheFinder" in note.content


async def test_patch_unknown_heading_explains_itself(backend):
    with pytest.raises(Exception) as exc:
        await backend.patch_note(
            "Projects/NicheFinder.md", PatchTargetType.HEADING, "Nonexistent", "x"
        )
    assert "not found" in str(exc.value)


async def test_trash_keeps_note_recoverable(backend, vault):
    trashed = await backend.trash_note("Inbox.md")
    assert trashed == ".trash/Inbox.md"
    assert (vault / ".trash" / "Inbox.md").exists()
    assert not (vault / "Inbox.md").exists()


async def test_move_note_refuses_to_clobber(backend):
    with pytest.raises(NoteExistsError):
        await backend.move_note("Inbox.md", "Projects/NicheFinder.md")
    await backend.move_note("Inbox.md", "Projects/Inbox.md")
    assert await backend.note_exists("Projects/Inbox.md")
