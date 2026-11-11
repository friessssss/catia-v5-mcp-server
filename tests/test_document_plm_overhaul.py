"""Document and PLM overhaul (0.4.0): unsaved-changes protection on close,
typed refusal of file opening on 3DEXPERIENCE, is_active / is_modified per
editor, save previews that name the loaded children, structured PLM search /
open / attributes, deterministic open by PLM_ExternalID or physical id, and
product-tree paging.

Tool classes are driven directly against in-memory doubles; one test goes
through the server to check the UNSAVED_CHANGES code reaches the client.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from catia_mcp.connection import PLATFORM_3DX, PLATFORM_V5, CATIAConnection
from catia_mcp.errors import (
    AmbiguousTarget,
    CATIAToolError,
    InvalidArgument,
    ObjectNotFound,
    UnsupportedCapability,
)
from catia_mcp.plm import PLMSession, normalize_physical_id, walk_tree
from catia_mcp.tools.document import DocumentTools, UnsavedChanges
from catia_mcp.tools.plm import PLMTools
from tests.fakes import App3DX, Coll, OpenService, PLMObject, SearchService, make_part

PID = "0123456789ABCDEF0123456789ABCDEF"
OTHER_PID = "FEDCBA9876543210FEDCBA9876543210"


def connected(app, platform=PLATFORM_3DX) -> CATIAConnection:
    conn = CATIAConnection(platform=platform)
    conn.app = app
    conn.platform = platform
    return conn


def documents(app, platform=PLATFORM_3DX) -> DocumentTools:
    return DocumentTools(connected(app, platform))


def plm_tools(app) -> PLMTools:
    return PLMTools(connected(app))


# ── Doubles ──


class V5Document:
    def __init__(self, name, saved=None, kind="Part"):
        self.Name = name
        self.FullName = f"C:\\work\\{name}"
        self.events: list[str] = []
        if saved is not None:
            self.Saved = saved
        setattr(self, kind, SimpleNamespace(Name=name.split(".")[0]))

    def Save(self):
        self.events.append("save")

    def Close(self):
        self.events.append("close")

    def Activate(self):
        self.events.append("activate")


def v5_app(*docs, active=0):
    opened: list[str] = []

    class Documents(Coll):
        def Open(self, path):
            opened.append(path)
            return docs[0]

    app = SimpleNamespace(
        Caption="CATIA V5",
        DisplayFileAlerts=True,
        Documents=Documents(list(docs)),
        ActiveDocument=docs[active] if docs else None,
        opened=opened,
    )
    return app


def saved_part(title, **attrs):
    """A part whose representation already lives in the database."""
    rep = PLMObject(
        V_Name=title, PLM_ExternalID=f"rep-{title}", owner="jane.doe", current="IN_WORK", **attrs
    )
    return make_part(title, rep)


def child(name, title, **reference_attrs):
    reference = PLMObject(V_Name=title, PLM_ExternalID=f"prd-{title}", **reference_attrs)
    instance = PLMObject(PLM_ExternalID=name)
    instance.ReferenceInstanceOf = reference
    return SimpleNamespace(Name=name, InstanceOccurrenceOf=instance, Occurrences=Coll())


def open_product(app, children, **root_attrs):
    attrs = {"V_Name": "Rig", "PLM_ExternalID": "prd-Rig", "owner": "jane.doe", "current": "IN_WORK"}
    attrs.update(root_attrs)
    reference = PLMObject(**attrs)
    reference.RepInstances = Coll()
    root = SimpleNamespace(ReferenceRootOccurrenceOf=reference, Occurrences=Coll(list(children)))
    app.open_editor(root, "Rig A.1", {"PLMProductService": SimpleNamespace(RootOccurrence=root)})
    return reference, root


def with_propagate(app):
    propagated: list[int] = []
    app.session_services["PLMPropagateService"] = SimpleNamespace(
        PLMPropagate=lambda: propagated.append(1)
    )
    return propagated


# ── catia_close_document: V5 ──


def test_v5_dirty_document_is_not_closed_without_an_explicit_choice():
    doc = V5Document("Bracket.CATPart", saved=False)
    tools = documents(v5_app(doc), PLATFORM_V5)
    with pytest.raises(UnsavedChanges) as info:
        tools.execute("catia_close_document", {})
    error = info.value
    assert error.code == "UNSAVED_CHANGES" and error.modified is False
    assert "Bracket.CATPart" in str(error) and "save=true" in str(error) and "discard_changes=true" in str(error)
    assert error.data["dirty"] == [
        {"name": "Bracket.CATPart", "reason": "unsaved changes (Document.Saved is False)"}
    ]
    assert doc.events == []


def test_v5_clean_document_closes_without_a_flag():
    doc = V5Document("Bracket.CATPart", saved=True)
    result = documents(v5_app(doc), PLATFORM_V5).execute("catia_close_document", {})
    assert doc.events == ["close"]
    assert result["ok"] and result["data"]["was_modified"] is False
    assert result["data"]["changes_discarded"] is False and result["effects"]["modified"] is False


def test_v5_unreadable_state_requires_the_explicit_choice():
    doc = V5Document("Bracket.CATPart")  # no Saved member
    tools = documents(v5_app(doc), PLATFORM_V5)
    with pytest.raises(UnsavedChanges, match="cannot be read") as info:
        tools.execute("catia_close_document", {})
    assert info.value.data["is_modified"] is None and doc.events == []
    discarded = tools.execute("catia_close_document", {"discard_changes": True})
    assert doc.events == ["close"] and discarded["data"]["was_modified"] is None


def test_v5_save_or_discard_close_a_dirty_document():
    saved = V5Document("A.CATPart", saved=False)
    result = documents(v5_app(saved), PLATFORM_V5).execute("catia_close_document", {"save": True})
    assert saved.events == ["save", "close"] and result["data"]["saved"] is True
    assert result["effects"]["modified"] is True

    dropped = V5Document("B.CATPart", saved=False)
    result = documents(v5_app(dropped), PLATFORM_V5).execute(
        "catia_close_document", {"discard_changes": True}
    )
    assert dropped.events == ["close"] and result["data"]["changes_discarded"] is True
    assert "unsaved changes discarded" in result["message"]


def test_v5_clean_product_with_dirty_child_is_not_closed_silently():
    product = V5Document("Rig.CATProduct", saved=True, kind="Product")
    part = V5Document("Bolt.CATPart", saved=False)
    tools = documents(v5_app(product, part), PLATFORM_V5)
    with pytest.raises(UnsavedChanges) as info:
        tools.execute("catia_close_document", {})
    error = info.value
    assert error.code == "UNSAVED_CHANGES" and error.modified is False
    assert [entry["name"] for entry in error.data["dirty"]] == ["Bolt.CATPart"]
    assert "Bolt.CATPart" in str(error) and "may unload" in str(error)
    assert product.events == [] and part.events == []


def test_v5_dirty_product_with_dirty_child_lists_both():
    product = V5Document("Rig.CATProduct", saved=False, kind="Product")
    part = V5Document("Bolt.CATPart", saved=False)
    with pytest.raises(UnsavedChanges) as info:
        documents(v5_app(product, part), PLATFORM_V5).execute("catia_close_document", {})
    assert [entry["name"] for entry in info.value.data["dirty"]] == ["Rig.CATProduct", "Bolt.CATPart"]
    assert product.events == []


def test_v5_close_save_true_reports_unsaved_children():
    product = V5Document("Rig.CATProduct", saved=False, kind="Product")
    part = V5Document("Bolt.CATPart", saved=False)
    result = documents(v5_app(product, part), PLATFORM_V5).execute("catia_close_document", {"save": True})
    assert product.events == ["save", "close"] and part.events == []  # only what was asked is written
    assert result["data"]["other_unsaved_documents"] == ["Bolt.CATPart"]
    assert any("Bolt.CATPart" in w and "does not write" in w for w in result["warnings"])
    assert "1 other document(s) with unsaved changes were not saved" in result["message"]


def test_v5_close_discard_lists_other_unsaved_documents():
    product = V5Document("Rig.CATProduct", saved=True, kind="Product")
    part = V5Document("Bolt.CATPart", saved=False)
    result = documents(v5_app(product, part), PLATFORM_V5).execute(
        "catia_close_document", {"discard_changes": True}
    )
    assert product.events == ["close"] and part.events == []
    assert result["data"]["other_unsaved_documents"] == ["Bolt.CATPart"]
    assert any("Bolt.CATPart" in w and "may be lost" in w for w in result["warnings"])


def test_v5_closing_a_part_is_not_held_up_by_other_documents():
    part = V5Document("Bracket.CATPart", saved=True)
    other = V5Document("Bolt.CATPart", saved=False)
    result = documents(v5_app(part, other), PLATFORM_V5).execute("catia_close_document", {})
    assert part.events == ["close"] and other.events == []
    assert result["data"]["other_unsaved_documents"] == [] and result["warnings"] == []


def test_v5_clean_product_with_clean_children_closes_without_a_flag():
    product = V5Document("Rig.CATProduct", saved=True, kind="Product")
    part = V5Document("Bolt.CATPart", saved=True)
    result = documents(v5_app(product, part), PLATFORM_V5).execute("catia_close_document", {})
    assert product.events == ["close"] and result["warnings"] == []
    assert result["data"]["changes_discarded"] is False


def test_save_and_discard_together_are_refused_before_catia_is_touched():
    doc = V5Document("A.CATPart", saved=False)
    with pytest.raises(InvalidArgument, match="contradict"):
        documents(v5_app(doc), PLATFORM_V5).execute(
            "catia_close_document", {"save": True, "discard_changes": True}
        )
    assert doc.events == []


# ── catia_close_document: 3DEXPERIENCE ──


def test_3dx_close_always_needs_a_choice_and_lists_what_is_known_unsaved():
    app = App3DX()
    propagated = with_propagate(app)
    open_product(app, [child("Bolt.1", "Bolt"), child("Nut.1", "Nut", owner="jane.doe", current="IN_WORK")])
    window = app.ActiveWindow
    with pytest.raises(UnsavedChanges) as info:
        documents(app).execute("catia_close_document", {})
    # The saved root's own state is unreadable, but a never-saved child is certain.
    assert info.value.data["dirty"] == [{"name": "Bolt", "reason": "child never saved to the database"}]
    assert "Bolt" in str(info.value) and window.closed is False and propagated == []


def test_3dx_close_of_saved_content_says_the_state_cannot_be_read():
    app = App3DX()
    app.open_editor(saved_part("Bracket"), "Bracket A.1")
    with pytest.raises(UnsavedChanges, match="cannot be read") as info:
        documents(app).execute("catia_close_document", {})
    assert info.value.data["dirty"] == [] and app.ActiveWindow.closed is False


def test_3dx_never_saved_content_is_reported_as_unsaved():
    app = App3DX()
    app.open_editor(make_part("Sketchy"), "Sketchy")  # no owner / maturity: never saved
    with pytest.raises(UnsavedChanges, match="has unsaved changes") as info:
        documents(app).execute("catia_close_document", {})
    assert info.value.data["dirty"][0]["name"] == "Sketchy"
    assert "never saved" in info.value.data["dirty"][0]["reason"]


def test_3dx_close_with_save_propagates_first_and_discard_does_not():
    app = App3DX()
    propagated = with_propagate(app)
    app.open_editor(saved_part("Bracket"), "Bracket A.1")
    first = app.ActiveWindow
    result = documents(app).execute("catia_close_document", {"save": True})
    assert propagated == [1] and first.closed is True
    assert result["data"]["saved"] is True and "saved to the database first" in result["message"]

    app.open_editor(make_part("Scratch"), "Scratch")
    second = app.ActiveWindow
    result = documents(app).execute("catia_close_document", {"discard_changes": True})
    assert propagated == [1] and second.closed is True
    assert result["data"]["changes_discarded"] is True and result["effects"]["modified"] is False


def test_close_schema_declares_both_choices_and_the_guard_arguments():
    definition = next(
        d for d in documents(App3DX()).get_tool_definitions() if d["name"] == "catia_close_document"
    )
    schema = definition["inputSchema"]
    assert set(schema["properties"]) == {"save", "discard_changes", "target_id", "allow_protected_write"}
    assert schema["additionalProperties"] is False
    assert definition["annotations"]["destructiveHint"] is True


def test_unsaved_changes_reach_the_client_as_a_typed_error():
    from catia_mcp.server import CATIAMCPServer

    app = App3DX()
    app.open_editor(make_part("Sketchy"), "Sketchy")

    async def body():
        server = CATIAMCPServer(platform="3dx")
        server.connection.app = app
        server.connection.platform = PLATFORM_3DX
        try:
            return await server.call_tool("catia_close_document", {})
        finally:
            await server.close()

    result = asyncio.run(body())
    assert result.isError and result.structuredContent["code"] == "UNSAVED_CHANGES"
    assert result.structuredContent["effects"]["modified"] is False
    assert app.ActiveWindow.closed is False


# ── catia_open_document ──


def test_open_document_on_3dexperience_never_calls_documents_open():
    app = App3DX()
    app.Documents = SimpleNamespace(Open=lambda path: pytest.fail("Documents.Open called"))
    with pytest.raises(UnsupportedCapability, match="catia_open_from_database") as info:
        documents(app).execute("catia_open_document", {"file_path": "C:/parts/x.CATPart"})
    assert info.value.modified is False and "catia_search_database" in str(info.value)


def test_v5_open_document_returns_a_structured_result(tmp_path):
    path = tmp_path / "Bracket.CATPart"
    path.write_text("x")
    doc = V5Document("Bracket.CATPart", saved=True)
    app = v5_app(doc)
    result = documents(app, PLATFORM_V5).execute("catia_open_document", {"file_path": str(path)})
    assert app.opened == [str(path)]
    assert result["ok"] and result["data"]["name"] == "Bracket.CATPart"
    assert result["data"]["type"] == "CATPart"


# ── catia_list_documents ──


def test_list_documents_reports_is_active_and_is_modified_per_editor():
    app = App3DX()
    app.open_editor(saved_part("Bracket", revision="A.1"), "Bracket A.1")
    app.open_editor(make_part("Scratch"), "Scratch")
    result = documents(app).execute("catia_list_documents", {})
    first, second = result["data"]["editors"]
    assert first["is_active"] is False and second["is_active"] is True
    assert first["id"] == "rep-Bracket" and first["revision"] == "A.1" and first["maturity"] == "IN_WORK"
    # Saved content: the state is unknown, never reported as clean.
    assert first["is_modified"] is None and first["is_modified_source"] is None
    assert second["is_modified"] is True and "never saved" in second["is_modified_source"]
    assert result["data"]["windows"] == ["Bracket A.1", "Scratch"]
    assert any("is_modified is null" in warning for warning in result["warnings"])
    assert result["effects"]["modified"] is False


def test_v5_list_documents_reads_the_saved_flag():
    clean = V5Document("A.CATPart", saved=True)
    dirty = V5Document("B.CATProduct", saved=False, kind="Product")
    result = documents(v5_app(clean, dirty, active=1), PLATFORM_V5).execute("catia_list_documents", {})
    rows = result["data"]["documents"]
    assert [(r["name"], r["type"], r["is_active"], r["is_modified"]) for r in rows] == [
        ("A.CATPart", "CATPart", False, False),
        ("B.CATProduct", "CATProduct", True, True),
    ]
    assert rows[0]["is_modified_source"] == "Document.Saved"


def test_no_recent_documents_tool_is_invented():
    names = {d["name"] for d in documents(App3DX()).get_tool_definitions()}
    assert "catia_list_recent" not in names  # no documented automation source


# ── catia_save_document: the preview names the loaded children ──


def test_save_preview_names_never_saved_and_protected_children(monkeypatch):
    monkeypatch.setenv("CATIA_MCP_USER", "jane.doe")
    app = App3DX()
    propagated = with_propagate(app)
    open_product(
        app,
        [
            child("Bolt.1", "Bolt"),  # never saved
            child("Bolt.2", "Bolt"),  # second instance of the same reference
            child("Frame.1", "Frame", owner="john.roe", current="IN_WORK"),
            child("Std.1", "Standard Pin", owner="jane.doe", current="RELEASED"),
            child("Plate.1", "Plate", owner="jane.doe", current="IN_WORK"),
        ],
    )
    result = documents(app).execute("catia_save_document", {"preview": True})
    assert propagated == [] and result["effects"]["modified"] is False
    assert "Preview, nothing saved" in result["message"]
    assert "4 child reference(s)" in result["message"]
    assert "Never saved, will be created: Bolt." in result["message"]
    assert "Frame (owned by john.roe)" in result["message"]
    data = result["data"]
    assert data["saved"] is False and data["root"]["id"] == "prd-Rig"
    children = {row["title"]: row for row in data["children"]}
    assert children["Bolt"]["instances"] == 2 and children["Bolt"]["never_saved"] is True
    assert children["Frame"]["protected"] == "owned by john.roe"
    assert children["Standard Pin"]["protected"] == "maturity RELEASED"
    assert children["Plate"]["protected"] is None and children["Plate"]["never_saved"] is False
    assert data["children_never_saved"] == ["Bolt"]
    assert any("write guard checks only the root" in warning for warning in result["warnings"])


def test_save_reports_the_same_scope_and_propagates():
    app = App3DX()
    propagated = with_propagate(app)
    open_product(app, [child("Bolt.1", "Bolt")])
    result = documents(app).execute("catia_save_document", {})
    assert propagated == [1] and result["data"]["saved"] is True
    assert result["effects"]["modified"] is True and result["data"]["children_never_saved"] == ["Bolt"]
    assert "database" in result["message"]


def test_save_preview_of_content_without_children_stays_quiet():
    app = App3DX()
    with_propagate(app)
    app.open_editor(saved_part("Bracket"), "Bracket A.1")
    result = documents(app).execute("catia_save_document", {"preview": True})
    assert result["data"]["children"] == [] and "child reference" not in result["message"]


def test_v5_save_preview_names_other_unsaved_documents():
    assembly = V5Document("Rig.CATProduct", saved=False, kind="Product")
    part = V5Document("Bolt.CATPart", saved=False)
    clean = V5Document("Nut.CATPart", saved=True)
    result = documents(v5_app(assembly, part, clean), PLATFORM_V5).execute(
        "catia_save_document", {"preview": True}
    )
    assert result["data"]["other_unsaved_documents"] == ["Bolt.CATPart"]
    assert "Bolt.CATPart" in result["message"] and assembly.events == []


# ── PLM search ──


def revisions():
    return [
        PLMObject(V_Name="Bracket", PLM_ExternalID="prd-1", revision="A.1", current="RELEASED", physicalid=PID),
        PLMObject(V_Name="Bracket", PLM_ExternalID="prd-1", revision="B.1", current="IN_WORK"),
        PLMObject(V_Name="Bracket L", PLM_ExternalID="prd-2", revision="A.1"),
    ]


def test_search_returns_normalized_rows_with_maturity_and_paging():
    app = App3DX()
    app.session_services["Search"] = SearchService(revisions())
    result = plm_tools(app).execute("catia_search_database", {"query": "Brack*", "max_results": 2})
    data = result["data"]
    assert result["ok"] and result["effects"]["modified"] is False
    assert data["total"] == 3 and data["returned"] == 2 and data["next_offset"] == 2
    assert data["results"][0] == {
        "index": 1,
        "title": "Bracket",
        "name": "prd-1",
        "revision": "A.1",
        "maturity": "RELEASED",
        "physical_id": PID,
    }
    page = plm_tools(app).execute("catia_search_database", {"query": "Brack*", "offset": 2})["data"]
    assert [row["index"] for row in page["results"]] == [3] and page["has_more"] is False


def test_search_with_no_hits_is_an_empty_ok_result():
    app = App3DX()
    app.session_services["Search"] = SearchService([])
    result = plm_tools(app).execute("catia_search_database", {"query": "nothing"})
    assert result["ok"] and result["data"]["results"] == [] and result["data"]["total"] == 0


# ── Deterministic open ──


class PhysicalIdSearch(SearchService):
    """Session search that really filters by physical id: it answers only
    for `known_id`."""

    def __init__(self, results, known_id):
        super().__init__(results)
        self.all_results = list(results)
        self.known_id = known_id

    def Search(self):
        super().Search()
        hit = self.criteria[-1] == ("physicalid", self.known_id)
        self.DatabaseSearch.Results = Coll(self.all_results if hit else [])


def opening_app(entities, search=None):
    app = App3DX()
    service = search or SearchService(entities)
    app.session_services["Search"] = service
    opener = OpenService(app, lambda entity: make_part(entity.attributes["V_Name"]))
    app.session_services["PLMOpenService"] = opener
    return app, service, opener


def test_open_by_plm_external_id_and_revision_is_exact():
    entities = revisions()[:1]
    app, search, opener = opening_app(entities)
    result = plm_tools(app).execute(
        "catia_open_from_database", {"plm_external_id": "prd-1", "revision": "A.1"}
    )
    assert search.criteria == [("PLM_ExternalID", "prd-1"), ("revision", "A.1")]
    assert opener.opened == entities
    data = result["data"]
    assert data["matched_by"] == "plm_external_id" and data["opened"]["maturity"] == "RELEASED"
    assert data["editor"] == {"type": "part", "title": "Bracket"}
    assert data["editors_after"] == data["editors_before"] + 1 and result["warnings"] == []
    assert data["revision_verified"] is True


@pytest.mark.parametrize("selector", [{"plm_external_id": "prd-1"}, {"title": "Bracket"}])
def test_open_refuses_a_different_revision_than_the_one_requested(selector):
    # The search answers with revision B.1 only (criterion ignored, or A.1 does not exist).
    app, _search, opener = opening_app(revisions()[1:2])
    with pytest.raises(ObjectNotFound, match=r"revision\(s\) B\.1") as info:
        plm_tools(app).execute("catia_open_from_database", {**selector, "revision": "A.1"})
    assert info.value.modified is False and opener.opened == []


def test_open_by_revision_picks_the_matching_one_when_search_ignores_the_criterion():
    entities = revisions()[:2]
    app, _search, opener = opening_app(entities)
    result = plm_tools(app).execute(
        "catia_open_from_database", {"plm_external_id": "prd-1", "revision": "b.1"}
    )
    assert opener.opened == [entities[1]]
    assert result["data"]["opened"]["revision"] == "B.1" and result["data"]["revision_verified"] is True
    assert result["warnings"] == []


def test_open_with_an_unreadable_revision_is_flagged_not_silently_trusted():
    entities = [PLMObject(V_Name="Bracket", PLM_ExternalID="prd-1")]  # revision cannot be read back
    app, _search, opener = opening_app(entities)
    result = plm_tools(app).execute(
        "catia_open_from_database", {"plm_external_id": "prd-1", "revision": "A.1"}
    )
    assert opener.opened == entities and result["data"]["revision_verified"] is False
    assert any("could not be read back" in warning for warning in result["warnings"])


def test_index_with_a_revision_must_point_at_that_revision():
    app, _search, opener = opening_app(revisions()[:2])
    with pytest.raises(ObjectNotFound, match="B.1"):
        plm_tools(app).execute(
            "catia_open_from_database", {"title": "Bracket", "revision": "A.1", "index": 2}
        )
    assert opener.opened == []
    plm_tools(app).execute("catia_open_from_database", {"title": "Bracket", "revision": "A.1", "index": 1})
    assert [e.attributes["revision"] for e in opener.opened] == ["A.1"]


class RevisionBlindSearch(SearchService):
    """Session whose search can be reset, but answers nothing once a
    'revision' criterion is set (the criterion name is not understood)."""

    def __init__(self, results):
        super().__init__(results)
        self.all_results = list(results)
        self.DatabaseSearch.ClearCriteria = self.criteria.clear

    def Search(self):
        super().Search()
        blind = any(name == "revision" for name, _value in self.criteria)
        self.DatabaseSearch.Results = Coll([] if blind else self.all_results)


def test_revision_is_selected_by_read_back_when_the_criterion_finds_nothing():
    entities = revisions()[:2]
    app, search, opener = opening_app(entities, search=RevisionBlindSearch(entities))
    result = plm_tools(app).execute(
        "catia_open_from_database", {"plm_external_id": "prd-1", "revision": "B.1"}
    )
    assert search.searched == 2 and search.criteria == [("PLM_ExternalID", "prd-1")]
    assert opener.opened == [entities[1]] and result["data"]["revision_verified"] is True

    # Without the criterion an unreadable revision proves nothing: not opened.
    unreadable = [PLMObject(V_Name="Bracket", PLM_ExternalID="prd-1")]
    app, _search, opener = opening_app(unreadable, search=RevisionBlindSearch(unreadable))
    with pytest.raises(ObjectNotFound, match="unreadable"):
        plm_tools(app).execute(
            "catia_open_from_database", {"plm_external_id": "prd-1", "revision": "B.1"}
        )
    assert opener.opened == []


def test_open_by_plm_external_id_refuses_to_guess_between_revisions():
    app, _search, opener = opening_app(revisions()[:2])
    with pytest.raises(AmbiguousTarget, match="revision"):
        plm_tools(app).execute("catia_open_from_database", {"plm_external_id": "prd-1"})
    assert opener.opened == []


def test_open_by_plm_external_id_drops_results_that_are_not_that_id():
    app, _search, opener = opening_app(revisions())  # the fake search returns everything
    with pytest.raises(AmbiguousTarget):
        plm_tools(app).execute("catia_open_from_database", {"plm_external_id": "prd-1"})
    app, _search, opener = opening_app(revisions())
    plm_tools(app).execute("catia_open_from_database", {"plm_external_id": "prd-2"})
    assert [e.attributes["PLM_ExternalID"] for e in opener.opened] == ["prd-2"]
    with pytest.raises(InvalidArgument, match="wildcards"):
        plm_tools(app).execute("catia_open_from_database", {"plm_external_id": "prd-*"})


def test_open_by_physical_id_accepts_only_a_verified_or_single_result():
    entities = revisions()
    app, search, opener = opening_app(entities)
    result = plm_tools(app).execute("catia_open_from_database", {"physical_id": PID.lower()})
    assert search.criteria == [("physicalid", PID)]
    assert opener.opened == [entities[0]]  # the one whose read-back id matches
    assert result["data"]["physical_id_verified"] is True and result["warnings"] == []

    # The id cannot be read back, but the search provably filters by it: a
    # control search for another id returns nothing.
    single = [PLMObject(V_Name="Bolt", PLM_ExternalID="prd-9")]
    app, search, opener = opening_app(single, search=PhysicalIdSearch(single, PID))
    result = plm_tools(app).execute("catia_open_from_database", {"physical_id": PID})
    assert opener.opened == single and result["data"]["physical_id_verified"] is False
    assert any("could not be read back" in warning for warning in result["warnings"])
    assert search.searched == 2 and search.criteria[-1][1] != PID  # the control search


def test_open_by_physical_id_refuses_a_search_that_does_not_filter():
    # Stale criteria / unknown criterion: the search has no way to reset and
    # answers with the same single unreadable object whatever id is asked.
    single = [PLMObject(V_Name="Bolt", PLM_ExternalID="prd-9")]
    app, search, opener = opening_app(single)
    with pytest.raises(UnsupportedCapability, match="does not filter by physical id") as info:
        plm_tools(app).execute("catia_open_from_database", {"physical_id": PID})
    assert info.value.modified is False and "plm_external_id" in str(info.value)
    assert opener.opened == [] and search.searched == 2


def test_open_by_physical_id_never_opens_a_mismatch_or_an_unconfirmed_set():
    wrong = [PLMObject(V_Name="Other", PLM_ExternalID="prd-7", physicalid=OTHER_PID)]
    app, _search, opener = opening_app(wrong)
    with pytest.raises(ObjectNotFound, match="none of which reads back"):
        plm_tools(app).execute("catia_open_from_database", {"physical_id": PID})
    unreadable = [PLMObject(V_Name="A", PLM_ExternalID="a"), PLMObject(V_Name="B", PLM_ExternalID="b")]
    app, _search, opener2 = opening_app(unreadable)
    with pytest.raises(AmbiguousTarget, match="cannot be confirmed"):
        plm_tools(app).execute("catia_open_from_database", {"physical_id": PID})
    app, _search, opener3 = opening_app([])
    with pytest.raises(ObjectNotFound, match="plm_external_id"):
        plm_tools(app).execute("catia_open_from_database", {"physical_id": PID})
    assert opener.opened == opener2.opened == opener3.opened == []


def test_a_session_that_cannot_search_by_physical_id_points_to_the_name():
    class RefusingSearch(SearchService):
        def Search(self):
            raise RuntimeError("Unknown attribute physicalid")

    app, _search, opener = opening_app([], search=RefusingSearch([]))
    with pytest.raises(UnsupportedCapability, match="plm_external_id") as info:
        plm_tools(app).execute("catia_open_from_database", {"physical_id": PID})
    assert info.value.modified is False and opener.opened == []


@pytest.mark.parametrize(
    "arguments, reason",
    [
        ({}, "exactly one"),
        ({"title": "Bracket", "physical_id": PID}, "exactly one"),
        ({"physical_id": "xyz"}, "32 hexadecimal"),
        ({"physical_id": PID, "revision": "A.1"}, "do not apply"),
        ({"plm_external_id": "prd-1", "attribute": "V_Name"}, "only applies together with 'title'"),
    ],
)
def test_open_selector_arguments_are_validated(arguments, reason):
    app, _search, opener = opening_app(revisions())
    with pytest.raises(InvalidArgument, match=reason):
        plm_tools(app).execute("catia_open_from_database", arguments)
    assert opener.opened == []


def test_physical_id_normalisation():
    assert normalize_physical_id(f"  {PID.lower()} ") == PID
    with pytest.raises(InvalidArgument):
        normalize_physical_id(PID[:-1])


def test_open_schema_offers_the_three_selectors_and_is_closed():
    definition = next(
        d for d in plm_tools(App3DX()).get_tool_definitions() if d["name"] == "catia_open_from_database"
    )
    schema = definition["inputSchema"]
    assert {"title", "plm_external_id", "physical_id", "revision", "index"} <= set(schema["properties"])
    assert schema["additionalProperties"] is False and "required" not in schema


# ── PLM attributes ──


def test_attributes_result_carries_the_maturity_even_when_not_asked_for():
    app = App3DX()
    app.open_editor(saved_part("Bracket"), "Bracket A.1")
    result = plm_tools(app).execute("catia_get_plm_attributes", {"names": ["V_Name", "V_description"]})
    data = result["data"]
    assert data["attributes"] == {"V_Name": "Bracket"} and data["unavailable"] == ["V_description"]
    assert data["maturity"] == "IN_WORK" and result["effects"]["modified"] is False

    app.open_editor(make_part("Scratch"), "Scratch")
    unsaved = plm_tools(app).execute("catia_get_plm_attributes", {})
    assert unsaved["data"]["maturity"] is None
    assert any("never saved" in warning for warning in unsaved["warnings"])


def test_setting_an_attribute_to_its_current_value_is_a_no_change():
    app = App3DX()
    part = saved_part("Bracket", V_description="Rev B")
    app.open_editor(part, "Bracket A.1")
    same = plm_tools(app).execute("catia_set_plm_attributes", {"attributes": {"V_description": "Rev B"}})
    assert same["ok"] and same["code"] == "NO_CHANGE" and same["effects"]["modified"] is False
    changed = plm_tools(app).execute("catia_set_plm_attributes", {"attributes": {"V_description": "Rev C"}})
    assert changed["code"] == "OK" and changed["effects"]["modified"] is True
    assert changed["data"]["previous"] == {"V_description": "Rev B"}
    assert changed["data"]["changed"] == ["V_description"] and changed["warnings"] == []


def test_attributes_all_refused_is_a_typed_failure_that_changed_nothing():
    app = App3DX()
    part = saved_part("Bracket")
    app.open_editor(part, "Bracket A.1")

    def refuse(name, value):
        raise RuntimeError("read-only")

    part.Parent.SetAttributeValue = refuse
    with pytest.raises(CATIAToolError) as info:
        plm_tools(app).execute("catia_set_plm_attributes", {"attributes": {"owner": "me"}})
    assert info.value.code == "ATTRIBUTE_WRITE_REFUSED" and info.value.modified is False


def test_assigning_a_part_number_states_that_the_write_is_unverified():
    app = App3DX()
    reference, _root = open_product(app, [])
    result = plm_tools(app).execute("catia_assign_part_number", {"part_number": "1234567"})
    assert reference.attributes["V_PartNumber"] == "1234567"
    assert result["data"]["verified_in_session"] is True and result["data"]["verified_after_save"] is False
    assert any("UNVERIFIED" in warning for warning in result["warnings"])


# ── Product tree paging ──


def deep_product():
    leaves = [child(f"Bolt.{i}", "Bolt", owner="jane.doe", current="IN_WORK") for i in (1, 2, 3)]
    sub = child("Sub.1", "Sub", owner="jane.doe", current="FROZEN")
    sub.Occurrences = Coll(leaves[:2])
    app = App3DX()
    open_product(app, [sub, leaves[2]])
    return app


def test_product_tree_is_flat_preorder_with_depth_and_paths():
    result = plm_tools(deep_product()).execute("catia_get_product_tree", {})
    data = result["data"]
    assert data["root"]["title"] == "Rig" and data["total"] == 4 and data["has_more"] is False
    assert [(n["path"], n["depth"]) for n in data["nodes"]] == [
        ("Sub.1", 1),
        ("Sub.1/Bolt.1", 2),
        ("Sub.1/Bolt.2", 2),
        ("Bolt.3", 1),
    ]
    sub = data["nodes"][0]
    assert sub["kind"] == "sub-assembly" and sub["child_count"] == 2 and sub["maturity"] == "FROZEN"
    assert data["nodes"][1]["parent_path"] == "Sub.1" and data["nodes"][1]["kind"] == "part"


def test_product_tree_depth_limit_marks_what_was_cut():
    data = plm_tools(deep_product()).execute("catia_get_product_tree", {"max_depth": 1})["data"]
    assert [n["path"] for n in data["nodes"]] == ["Sub.1", "Bolt.3"]
    assert data["nodes"][0]["depth_truncated"] is True and data["depth_truncated"] is True
    assert data["nodes"][0]["child_count"] == 2  # still says how much is below


def test_product_tree_pages_with_limit_and_offset():
    tools = plm_tools(deep_product())
    first = tools.execute("catia_get_product_tree", {"limit": 3})["data"]
    assert first["returned"] == 3 and first["has_more"] is True and first["next_offset"] == 3
    last = tools.execute("catia_get_product_tree", {"limit": 3, "offset": first["next_offset"]})["data"]
    assert [n["path"] for n in last["nodes"]] == ["Bolt.3"] and last["next_offset"] is None
    beyond = tools.execute("catia_get_product_tree", {"offset": 99})["data"]
    assert beyond["nodes"] == [] and beyond["has_more"] is False


def test_walk_tree_stops_at_the_scan_cap_and_says_total_is_unknown():
    tree = {"root": [f"n{i}" for i in range(10)]}
    nodes, stats = walk_tree("root", lambda key: tree.get(key, []), max_depth=5, limit=3, scan_cap=6)
    assert [n.obj for n in nodes] == ["n0", "n1", "n2"]
    assert stats["total"] is None and stats["scan_cap_reached"] is True and stats["has_more"] is True


def test_v5_product_tree_uses_the_same_paging():
    bolt = SimpleNamespace(Name="Bolt.1", PartNumber="Bolt", Products=Coll())
    sub = SimpleNamespace(Name="Sub.1", PartNumber="Sub", Products=Coll([bolt]))
    product = SimpleNamespace(Name="Rig", PartNumber="Rig", Products=Coll([sub]))
    app = SimpleNamespace(Caption="CATIA V5", ActiveDocument=SimpleNamespace(Product=product))
    data = PLMTools(connected(app, PLATFORM_V5)).execute("catia_get_product_tree", {})["data"]
    assert data["platform"] == "V5" and data["root"] == {"name": "Rig", "part_number": "Rig"}
    assert [(n["path"], n["part_number"]) for n in data["nodes"]] == [("Sub.1", "Sub"), ("Sub.1/Bolt.1", "Bolt")]


# ── Component lookup by path ──


def test_locate_occurrence_accepts_a_path_and_reports_depth():
    app = deep_product()
    plm = PLMSession(connected(app))
    root = app.ActiveEditor.GetService("PLMProductService").RootOccurrence
    occurrence, parent, depth = plm.locate_occurrence(root, "Sub.1/Bolt.2")
    assert occurrence.Name == "Bolt.2" and parent.Name == "Sub.1" and depth == 2
    with pytest.raises(AmbiguousTarget):
        plm.locate_occurrence(root, "Bolt")  # three components share the title
    with pytest.raises(ObjectNotFound):
        plm.locate_occurrence(root, "Sub.1/Nope")


# ── Contract ──


def test_new_and_changed_document_and_plm_tools_are_annotated_and_closed():
    document_defs = {d["name"]: d for d in documents(App3DX()).get_tool_definitions()}
    plm_defs = {d["name"]: d for d in plm_tools(App3DX()).get_tool_definitions()}
    for definition in (
        document_defs["catia_open_document"],
        document_defs["catia_close_document"],
        document_defs["catia_list_documents"],
        *plm_defs.values(),
    ):
        assert definition["inputSchema"]["additionalProperties"] is False, definition["name"]
        assert {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} <= set(
            definition["annotations"]
        ), definition["name"]
    assert document_defs["catia_list_documents"]["annotations"]["readOnlyHint"] is True
    assert plm_defs["catia_get_product_tree"]["annotations"]["readOnlyHint"] is True


def test_every_document_tool_returns_a_structured_result():
    app = App3DX()
    app.open_editor(saved_part("Bracket"), "Bracket A.1")
    tools = documents(app)
    for name, arguments in (
        ("catia_list_documents", {}),
        ("catia_get_active_document_info", {}),
        ("catia_activate_document", {"name": "Bracket A.1"}),
        ("catia_save_document", {"preview": True}),
    ):
        result = tools.execute(name, arguments)
        assert result["ok"] is True and result["tool"] == name and isinstance(result["data"], dict)
    info = tools.execute("catia_get_active_document_info", {})["data"]
    assert info["type"] == "part" and info["id"] == "rep-Bracket" and info["maturity"] == "IN_WORK"
    assert info["is_modified"] is None
