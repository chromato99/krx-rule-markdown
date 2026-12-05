import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from krx_rule_markdown.collector import Client, RuleRevisionError, extract_state_history_id
from krx_rule_markdown.models import Item, hash_bytes
from krx_rule_markdown.markdown import load_documents, write_document
from krx_rule_markdown.sync import SyncRunner, sync_rules
from krx_rule_markdown.validate import validate_request_descriptor


def rule(history="202"):
    return Item(id="100", title="Example", book_id="100", document_type="rule",
                state_history_id=history, effective_date="2026-12-14")


def download_call(history, book="100"):
    return ('$(".goRdoc").click(function(){ $.ajax({type : "POST", url : "/web/regulation/downloadRuleFile.do", '
            f'data : {{bookid : "{book}", statehistoryid : "{history}", filecd : this.name}}}}); }});')


def page(history, text, book="100"):
    marker = f'<script>{download_call(history, book)}</script>' if history else ""
    return f'{marker}<div id="innerbody"><a name="bon1"><strong>제1조</strong></a><p>{text}</p></div>'.encode()


class RuleRevisionTests(unittest.TestCase):
    def setUp(self):
        self.client = Client("https://example.test")
        self.client.csrf = "test"

    def test_scheduled_view_supplies_body_hash_and_public_request(self):
        scheduled = page("202", "scheduled text")
        with patch.object(self.client, "post_form", side_effect=[page("101", "old text"), scheduled]) as post:
            doc = self.client.fetch_rule(rule())
        self.assertIn("scheduled text", doc.body)
        self.assertNotIn("old text", doc.source_content_html)
        self.assertEqual(doc.source_response_hash, hash_bytes(scheduled))
        self.assertNotIn("oldyn", post.call_args_list[0].args[1])
        self.assertEqual(post.call_args_list[1].args[1]["oldyn"], "N")
        self.assertEqual(doc.source_request["oldyn"], "N")
        self.assertEqual(doc.source_request["statehistoryid"], "202")
        self.assertEqual(doc.source_request["listed_statehistoryid"], "202")
        self.assertNotIn("_csrf", doc.source_request)

    def test_catalog_and_detail_dates_are_preserved_without_inventing_an_effective_date(self):
        node = dict(leaf=True, bookid='100', statehistoryid='202', title='규정',
                    promuldt='2026. 12. 2.', startdt='9999-12-31')
        with patch.object(self.client, 'tree_nodes', return_value=[node]):
            item, = self.client.walk_tree('0', [], 0)
        header = '[일부개정 2026. 12. 2 규정 제2522호 &lt;시행일 : 시행예정&gt;]'
        with patch.object(self.client, 'post_form', return_value=f'<p class="jang">{header}</p>'.encode() + page('202', '내용')):
            doc = self.client.fetch_rule(item)
        self.assertEqual(doc.source_request.get('catalog_promuldt'), node['promuldt'])
        self.assertEqual(doc.source_request.get('catalog_startdt'), node['startdt'])
        self.assertEqual(doc.source_request.get('detail_date_header'), '[일부개정 2026. 12. 2 규정 제2522호 <시행일 : 시행예정>]')
        self.assertEqual((doc.published_date, doc.effective_date), ('2026-12-02', ''))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'request.json'
            path.write_text(json.dumps(doc.source_request))
            self.assertEqual(validate_request_descriptor(path, 'test', doc), [])

    def test_matching_default_needs_only_one_request(self):
        with patch.object(self.client, "post_form", return_value=page("202", "correct")) as post:
            doc = self.client.fetch_rule(rule())
        self.assertEqual(post.call_count, 1)
        self.assertNotIn("oldyn", doc.source_request)

    def test_verified_edition_cannot_publish_an_incomplete_body(self):
        source = page("202", "content").decode()
        for reason, body in {
            'missing container': source.replace('id="innerbody"', 'id="other"'),
            'unclosed container': source.removesuffix('</div>'),
            'missing article inventory': source.replace('name="bon1"', ''),
            'lost supplementary article': source + '<a name="buc123">제1조(시행일)</a>',
        }.items():
            with (self.subTest(reason=reason), patch.object(self.client, "post_form", return_value=body.encode()),
                  self.assertRaisesRegex(RuleRevisionError, 'body|article')):
                self.client.fetch_rule(rule())

    def test_supplement_heading_and_unanchored_last_clause_cannot_be_lost(self):
        prefix = page('202', 'main').decode().removesuffix('</div>')
        title = '<p class="buchik_title"><a name="330029743">부칙 &lt;제2522호&gt;</a></p>'
        clause = '<div id="jo">이 규정은 <span>세칙으로 정하는 날</span>부터 시행한다.</div>'
        footer = '<a name="42">화면 닫기</a>'
        for inside, outside in [('', title + clause), (title, clause), (title + clause, clause)]:
            with (self.subTest(inside=inside), patch.object(self.client, 'post_form',
                  return_value=(prefix + inside + '</div>' + outside + footer).encode()),
                  self.assertRaisesRegex(RuleRevisionError, 'supplement')):
                self.client.fetch_rule(rule())
        with patch.object(self.client, 'post_form', return_value=(prefix + title + clause + '</div>' + footer).encode()):
            self.assertIn('부터 시행한다.', self.client.fetch_rule(rule()).body)

    def test_only_live_inline_download_metadata_identifies_the_edition(self):
        call = download_call("202")
        decoys = [
            f'<!-- <script>{call}</script> -->', f'<p>{call}</p>',
            f'<script type="application/json">{call}</script>',
            f'<script src="other.js">{call}</script>', f'<template><script>{call}</script></template>',
            f'<noscript><script>{call}</script></noscript>', f'<script>// {call}\n</script>',
            f'<script>/*\n{call}\n*/</script>', f"<script>var example = '{call}';</script>",
            f'<script>var example = `{call}`;</script>',
        ]
        for decoy in decoys:
            with self.subTest(decoy=decoy):
                self.assertEqual(extract_state_history_id(decoy), "")
                self.assertEqual(extract_state_history_id(decoy + page("101", "old").decode()), "101")
        self.assertEqual(extract_state_history_id('<script>obj.put("statehistoryid","202");</script>'), "")

    def test_only_the_portal_download_handler_supplies_positive_evidence(self):
        call = download_call("202")
        for inert in (call.replace('.goRdoc', '.demo'), call.replace('$.ajax', 'if (false) $.ajax')):
            with self.subTest(inert=inert):
                self.assertEqual(extract_state_history_id(f'<script>{inert}</script>'), "")

    def test_conflicting_markers_never_identify_an_edition(self):
        good = download_call("202")
        for other in (download_call("101"), download_call("202", "999"), 'obj.put("statehistoryid","101");',
                      "obj.put('statehistoryid','101');", "newForm.append($('<input/>', {name:'STATEHISTORYID',value:'101'}));"):
            for statements in ((good, other), (other, good)):
                with self.subTest(statements=statements):
                    self.assertEqual(extract_state_history_id('<script>' + ''.join(statements) + '</script>'), "")
        self.assertEqual(extract_state_history_id('<script>' + good * 2 + '</script>'), "202")
        self.assertEqual(extract_state_history_id('<script>' + good + '</script><script id="another">'
                                                  + download_call("101") + '</script>'), "")
        self.assertEqual(extract_state_history_id('<script>' + good + download_call("202", "999").replace('"', "'")
                                                  + '</script>'), "")

    def test_matching_history_from_wrong_book_cannot_verify_a_response(self):
        with patch.object(self.client, "post_form", return_value=page("202", "other book", "999")):
            with self.assertRaises(RuleRevisionError):
                self.client.fetch_rule(rule())

    def test_lookup_without_history_uses_catalog_and_updates_download_item(self):
        item = rule("")  # --rule-id and --recent-only do not supply a history ID.
        listed = rule()
        listed.category = "Market"
        with (patch.object(self.client, "walk_tree", return_value=[listed]) as catalog,
              patch.object(self.client, "post_form", side_effect=[page("101", "old"), page("202", "new")]) as post):
            doc = self.client.fetch_rule(item)
        catalog.assert_called_once()
        self.assertEqual(post.call_count, 2)
        self.assertEqual(item.state_history_id, "202")
        self.assertEqual(doc.category, "Market")

    def test_unlisted_or_missing_catalog_revision_is_not_trusted(self):
        for rows in ([], [rule("")]):
            client = Client(self.client.base_url)
            client.csrf = "test"
            with (self.subTest(rows=rows), patch.object(client, "walk_tree", return_value=rows) as tree,
                  patch.object(client, "post_form", return_value=page("", "unknown")) as post):
                with self.assertRaises(RuleRevisionError):
                    client.fetch_rule(rule(""))
                tree.assert_called_once()
                post.assert_not_called()

    def test_catalog_conflicts_or_missing_ids_abort_in_every_mode_before_detail_fetch(self):
        for histories in (("101", "202"), ("202", "101"), ("", "202"), ("202", ""), ("",)):
            leaves = [{"leaf": True, "bookid": "100", "title": "Example", "statehistoryid": h} for h in histories]
            for recent, single in ((False, ""), (True, ""), (False, "100")):
                with self.subTest(histories=histories, recent=recent, single=single), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp) / "data"
                    client = Client(self.client.base_url)
                    client.csrf = "test"
                    with (patch("krx_rule_markdown.sync.Client", return_value=client), patch.object(client, "bootstrap"),
                          patch.object(client, "tree_nodes", return_value=leaves),
                          patch.object(client, "recent_items", return_value=[rule("")]),
                          patch.object(client, "post_form", return_value=page("202", "unverified")) as post):
                        result = sync_rules(data_dir=root, base_url=client.base_url, limit=1, recent_only=recent,
                                            rule_id=single, download_attachments=False, language="ko")
                    self.assertNotEqual(result, 0)
                    post.assert_not_called()
                    self.assertFalse((root / 'manifest.json').exists())

    def test_identical_catalog_revisions_are_one_book(self):
        with patch.object(self.client, "walk_tree", return_value=[rule(), rule()]):
            self.assertEqual([r.state_history_id for r in self.client.current_rule_items()], ["202"])

    def test_bad_scheduled_reply_never_replaces_published_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            def sync():
                return sync_rules(data_dir=root, base_url=self.client.base_url, limit=1, recent_only=False,
                                  rule_id="", download_attachments=False, language="ko")
            with (patch("krx_rule_markdown.sync.Client", return_value=self.client),
                  patch.object(self.client, "bootstrap"), patch.object(self.client, "current_rule_items", return_value=[rule()]),
                  patch.object(self.client, "recent_items", return_value=[]),
                  patch.object(self.client, "post_form", return_value=page("202", "previously verified text"))):
                self.assertEqual(sync(), 0)
            snapshot = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            wrong = page("101", "wrong")
            conflict = (f'<script>{download_call("202")}{download_call("101")}</script>').encode() + page("", "ambiguous")
            for replies in ([wrong, page("303", "wrong again")], [wrong, page("", "missing marker")],
                            [conflict, conflict], [wrong, OSError("offline")], [TimeoutError("initial timeout")]):
                with (self.subTest(replies=replies), patch("krx_rule_markdown.sync.Client", return_value=self.client),
                      patch.object(self.client, "bootstrap"), patch.object(self.client, "current_rule_items", return_value=[rule()]),
                      patch.object(self.client, "recent_items", return_value=[]),
                      patch.object(self.client, "post_form", side_effect=replies)):
                    self.assertNotEqual(sync(), 0)
                    self.assertEqual(snapshot, {p: p.read_bytes() for p in root.rglob("*") if p.is_file()})
                    report = json.loads((root.parent / ".krx-rule-runs/latest.json").read_text())
                    self.assertEqual(report["result"], "failed")
                    self.assertEqual(report["documents"][-1]["outcome"], "failed")
                    self.assertIn("202", report["documents"][-1]["error"])

    def test_reused_body_still_updates_legacy_request_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = SyncRunner(data_dir=root, base_url=self.client.base_url, limit=1,
                                recent_only=False, rule_id="", download_attachments=False, language="ko")
            with patch.object(self.client, "post_form", return_value=page("202", "same text")):
                runner.write_korean_document(self.client.fetch_rule(rule()))
                previous = load_documents(root)[0]
                descriptor = root / previous.source_request_path
                legacy = json.loads(descriptor.read_text())
                del legacy["listed_statehistoryid"]
                descriptor.write_text(json.dumps(legacy))
                runner.existing_docs[("ko", "rule", previous.id)] = previous
                runner.write_korean_document(self.client.fetch_rule(rule()))
                self.assertEqual(json.loads(descriptor.read_text()).get("listed_statehistoryid"), "202")

    def test_offline_validation_checks_both_ids_and_view(self):
        with patch.object(self.client, "post_form", side_effect=[page("101", "old"), page("202", "new")]):
            doc = self.client.fetch_rule(rule())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "request.json"
            def errors(fields):
                path.write_text(json.dumps(fields))
                return validate_request_descriptor(path, "test", doc)
            self.assertEqual(errors(doc.source_request), [])
            for fields in ({"statehistoryid": "101"}, {"listed_statehistoryid": ""}, {"oldyn": "Y"}, {"bookid": "999"}):
                self.assertTrue(errors(doc.source_request | fields), fields)
            self.assertTrue(errors({k: v for k, v in doc.source_request.items() if k != "listed_statehistoryid"}))

    def test_reuse_refreshes_the_descriptor_named_by_existing_frontmatter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            runner = SyncRunner(data_dir=root, base_url=self.client.base_url, limit=1,
                                recent_only=False, rule_id="", download_attachments=False, language="ko")
            with patch.object(self.client, "post_form", return_value=page("101", "same text")):
                runner.write_korean_document(self.client.fetch_rule(rule("101")))
            previous, = load_documents(root)
            canonical = root / previous.source_request_path
            alternate = canonical.with_name("historical-request.json")
            canonical.rename(alternate)
            previous.source_request_path = alternate.relative_to(root).as_posix()
            write_document(root, previous)
            runner.existing_docs[("ko", "rule", previous.id)] = previous
            with patch.object(self.client, "post_form", side_effect=[page("101", "old"), page("202", "same text")]):
                accepted = self.client.fetch_rule(rule())
            runner.write_korean_document(accepted)
            published, = load_documents(root)
            self.assertEqual(json.loads((root / published.source_request_path).read_text()), accepted.source_request)
            self.assertFalse(canonical.exists())  # No orphaned descriptor left behind.

            outside = root.parent / "outside.json"
            outside.write_text("untouched")
            link = alternate.with_name("link.json")
            link.symlink_to(outside)
            for unsafe in ("../outside.json", str(outside), str(link.relative_to(root)), "ko/rules/other/request.json"):
                previous.source_request_path = unsafe
                with self.subTest(path=unsafe), self.assertRaises(ValueError):
                    runner.write_korean_document(accepted)
                self.assertEqual(outside.read_text(), "untouched")
