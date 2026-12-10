# -*- coding: utf-8 -*-
# Authorization tests for Wiki Page compare.
#
# The product imports frappe, which is not installed in this tree (requirements.txt
# names it with no version). The module installed below follows frappe version-13
# at ae7ed1b9ee5cf72397dd028067244ba93e1b68c8 (the version-13 commit on 2021-02-08,
# the day of wiki commit 0c9d11e1505996135893f1ac7891e0d37aa207b1):
#   frappe/app.py make_form_dict copies the query string into form_dict
#   frappe/model/document.py get_doc loads a row and does not call check_permission
#   frappe/database/database.py get_value / get_all run the filters with no permission check
#   frappe/__init__.py get_all forces ignore_permissions
#   frappe/permissions.py has_permission grants a doctype only to roles on its DocPerm
#   frappe/exceptions.py DoesNotExistError is the not-found error (HTTP 404)
# ghdiff itself is imported by wiki_page.py; that package is the one named in requirements.txt.

from __future__ import unicode_literals

import copy
import os
import re
import sys
import types
import unittest
from html import unescape


PRIVATE_CONTENT = "restricted-internal-note-marker"
PRIVATE_MESSAGE = "restricted-edit-message-marker"
PRIVATE_OWNER = "restricted-editor@example.com"
SWAPPED_CONTENT = "swapped-after-check-marker"
SWAPPED_MESSAGE = "swapped-after-check-message"
SWAPPED_OWNER = "swapped-after-check@example.com"
PUBLIC_EDIT_CONTENT = "public-second-revision-body"
PUBLIC_EDIT_MESSAGE = "public-edit-message"
PUBLIC_EDIT_OWNER = "public-editor@example.com"
HOME_CONTENT = "Welcome to the homepage of your wiki!"


def _install_frappe():
	frappe = types.ModuleType("frappe")
	frappe.__path__ = []

	class _dict(dict):
		def __getattr__(self, key):
			ret = self.get(key)
			if not ret and key.startswith("__"):
				raise AttributeError()
			return ret

		def __setattr__(self, key, value):
			self[key] = value

		def update(self, d):
			super(_dict, self).update(d)
			return self

	class ValidationError(Exception):
		http_status_code = 417

	class PermissionError(Exception):
		http_status_code = 403

	class DoesNotExistError(ValidationError):
		http_status_code = 404

	def _(msg, lang=None, context=None):
		return msg

	def throw(msg, exc=ValidationError, title=None, is_minimizable=None, wide=None, as_list=False):
		if isinstance(exc, type) and issubclass(exc, Exception):
			raise exc(msg)
		raise ValidationError(msg)

	def whitelist(fn=None, methods=None):
		def decorator(func):
			func.whitelisted = True
			return func

		if callable(fn):
			return decorator(fn)
		return decorator

	# DocPerm rows from wiki_page.json and wiki_page_revision.json.
	# Guest's roles are ["Guest"] (frappe/permissions.py get_roles). An ordinary
	# user also receives All and Guest, and not System Manager.
	docperms = {
		"Wiki Page": [{"role": "System Manager", "permlevel": 0, "read": 1, "write": 1, "create": 1, "delete": 1}],
		"Wiki Page Revision": [{"role": "System Manager", "permlevel": 0, "read": 1, "write": 1, "create": 1, "delete": 1}],
	}
	role_sets = {
		"Guest": ["Guest"],
		"Administrator": ["Administrator"],
	}

	def get_roles(user=None):
		if not user:
			user = frappe.session.user
		if user == "Guest":
			return ["Guest"]
		if user == "Administrator":
			return ["Administrator"]
		return list(role_sets.get(user, ["All", "Guest"]))

	def has_permission(doctype=None, ptype="read", doc=None, user=None, verbose=False, throw=False):
		if not user:
			user = frappe.session.user
		if user == "Administrator":
			return True
		roles = get_roles(user)
		applicable = [
			perm for perm in docperms.get(doctype, [])
			if perm["role"] in roles and perm.get("permlevel", 0) == 0
		]
		allowed = any(perm.get(ptype) for perm in applicable)
		if allowed:
			return True
		# No DocShare rows are created for these doctypes. get_shared is empty,
		# so false_if_not_shared returns False (frappe/permissions.py).
		return False

	utils = types.ModuleType("frappe.utils")

	def format_datetime(value, format=None):
		return "" if value is None else str(value)

	utils.format_datetime = format_datetime
	utils.md_to_html = lambda content: content

	website = types.ModuleType("frappe.website")
	website.__path__ = []
	website_utils = types.ModuleType("frappe.website.utils")
	website_utils.cleanup_page_name = lambda name: name
	website_generator = types.ModuleType("frappe.website.website_generator")

	class WebsiteGenerator(object):
		pass

	website_generator.WebsiteGenerator = WebsiteGenerator
	website.utils = website_utils
	website.website_generator = website_generator

	class _Session(object):
		def __init__(self):
			self.user = "Guest"

	frappe._dict = _dict
	frappe.ValidationError = ValidationError
	frappe.PermissionError = PermissionError
	frappe.DoesNotExistError = DoesNotExistError
	frappe._ = _
	frappe.throw = throw
	frappe.whitelist = whitelist
	frappe.has_permission = has_permission
	frappe.get_roles = get_roles
	frappe.utils = utils
	frappe.website = website
	frappe.session = _Session()
	frappe.form_dict = _dict()
	frappe.flags = _dict()
	frappe.local = _dict(form_dict=frappe.form_dict)

	def get_single(doctype):
		if doctype == "Wiki Settings":
			return _dict(logo=None, sidebar=None, name="Wiki Settings")
		throw("{0} not found".format(doctype), DoesNotExistError)

	frappe.get_single = get_single

	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	sys.modules["frappe.website"] = website
	sys.modules["frappe.website.utils"] = website_utils
	sys.modules["frappe.website.website_generator"] = website_generator
	return frappe


frappe = _install_frappe()

import wiki.wiki.doctype.wiki_page.wiki_page as wiki_page_module  # noqa: E402

WikiPage = wiki_page_module.WikiPage


class RevisionStore(object):
	"""In-memory stand-in for frappe.db.get_value / get_all / get_doc.

	get_doc mirrors frappe.model.document.get_doc + Document.load_from_db:
	it returns the row and does not call has_permission. A named read returns
	a snapshot, then applies a scheduled replacement so a second lookup of the
	same id can observe a different row than the one just checked.
	"""

	def __init__(self):
		self.rows = {}
		self.named_reads = {}
		self.swap_after = {}
		self.app_writes = []

	def add(self, row):
		stored = copy.deepcopy(row)
		self.rows[stored["name"]] = stored

	def schedule_swap(self, name, after_reads, replacement):
		self.swap_after[name] = {"after": after_reads, "row": copy.deepcopy(replacement)}

	def _match(self, row, filters):
		if filters is None:
			return True
		if isinstance(filters, str):
			return row.get("name") == filters
		for key, expected in filters.items():
			actual = row.get(key)
			if isinstance(expected, (list, tuple)):
				operator, rhs = expected[0], expected[1]
				if operator == "<" and not (actual < rhs):
					return False
				elif operator == ">" and not (actual > rhs):
					return False
				elif operator == "=" and actual != rhs:
					return False
				elif operator not in ("<", ">", "="):
					raise AssertionError("unhandled operator {0}".format(operator))
			elif actual != expected:
				return False
		return True

	def _sort(self, rows, order_by):
		parts = (order_by or "modified desc").split()
		field = parts[0]
		descending = len(parts) > 1 and parts[1].lower() == "desc"
		return sorted(rows, key=lambda row: row.get(field) or "", reverse=descending)

	def _read_named(self, name):
		row = self.rows.get(name)
		if row is None:
			return None
		snapshot = copy.deepcopy(row)
		self.named_reads[name] = self.named_reads.get(name, 0) + 1
		plan = self.swap_after.get(name)
		if plan and self.named_reads[name] >= plan["after"]:
			self.rows[name] = copy.deepcopy(plan["row"])
			del self.swap_after[name]
		return snapshot

	def get_value(self, doctype, filters=None, fieldname="name", ignore=None, as_dict=False,
			debug=False, order_by=None, cache=False, for_update=False):
		if doctype != "Wiki Page Revision":
			self.app_writes.append(("get_value", doctype))
			return None
		if isinstance(filters, str):
			snapshot = self._read_named(filters)
			matched = [snapshot] if snapshot else []
		else:
			matched = [copy.deepcopy(row) for row in self.rows.values() if self._match(row, filters)]
		matched = self._sort(matched, order_by)
		if not matched:
			return None
		row = matched[0]
		if fieldname == "*":
			return row
		fields = [fieldname] if isinstance(fieldname, str) else list(fieldname)
		if as_dict:
			return frappe._dict({field: row[field] for field in fields})
		if len(fields) > 1:
			return [row[field] for field in fields]
		return row[fields[0]]

	def get_all(self, doctype, filters=None, fields=None, **kwargs):
		# frappe.db.get_all -> frappe.get_all, which sets ignore_permissions.
		if doctype != "Wiki Page Revision":
			return []
		fields = fields or ["name"]
		matched = [row for row in self.rows.values() if self._match(row, filters)]
		return [frappe._dict({field: row[field] for field in fields}) for row in matched]

	def count(self, doctype, filters=None, debug=False, cache=False):
		if doctype != "Wiki Page Revision":
			return 0
		return len([row for row in self.rows.values() if self._match(row, filters)])

	def set_value(self, *args, **kwargs):
		self.app_writes.append(("set_value", args, kwargs))

	def sql(self, *args, **kwargs):
		self.app_writes.append(("sql", args))


def _bind_store(store):
	frappe.db = store

	def get_doc(doctype, name=None, *args, **kwargs):
		if doctype != "Wiki Page Revision":
			frappe.throw("{0} {1} not found".format(doctype, name), frappe.DoesNotExistError)
		# document.get_doc instantiates the controller, which load_from_db fills
		# from get_value. check_permission is not called on this path.
		row = store.get_value(doctype, name, "*", as_dict=True)
		if not row:
			frappe.throw(
				frappe._("{0} {1} not found").format(doctype, name),
				frappe.DoesNotExistError,
			)
		loaded = frappe._dict(row)
		loaded.doctype = doctype
		return loaded

	frappe.get_doc = get_doc


def _page(name, allow_guest, route, title, content):
	page = WikiPage.__new__(WikiPage)
	page.doctype = "Wiki Page"
	page.name = name
	page.allow_guest = allow_guest
	page.route = route
	page.title = title
	page.content = content
	page.published = 1
	return page


def _revision(name, wiki_page, content, message, owner, creation):
	return {
		"doctype": "Wiki Page Revision",
		"name": name,
		"wiki_page": wiki_page,
		"content": content,
		"message": message,
		"owner": owner,
		"creation": creation,
		"modified": creation,
	}


def _response_text(html):
	if not html:
		return ""
	text = unescape(html).replace("\xa0", " ")
	return re.sub(r"<[^>]+>", "", text)


def _text_of(obj, seen=None):
	if seen is None:
		seen = set()
	marker = id(obj)
	if marker in seen:
		return ""
	if isinstance(obj, str):
		return obj
	if obj is None or isinstance(obj, (int, float, bool)):
		return ""
	seen.add(marker)
	if isinstance(obj, dict):
		return "\n".join(_text_of(value, seen) for value in obj.values())
	if isinstance(obj, (list, tuple)):
		return "\n".join(_text_of(value, seen) for value in obj)
	if hasattr(obj, "__dict__"):
		return _text_of(vars(obj), seen)
	return str(obj)


def _set_query(args):
	# frappe/app.py make_form_dict: a multi-value query arg contributes its first value.
	frappe.form_dict = frappe._dict({
		key: value[0] if isinstance(value, (list, tuple)) else value
		for key, value in args.items()
	})
	frappe.local.form_dict = frappe.form_dict


def _render(context):
	from jinja2 import BaseLoader, Environment

	templates = os.path.join(os.path.dirname(__file__), "templates")
	# App root is the inner wiki package, so the include path
	# wiki/doctype/wiki_page/templates/compare.html resolves on disk.
	app_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))

	class Loader(BaseLoader):
		def get_source(self, environment, template):
			if template == "templates/doc.html":
				source = "{% block head_include %}{% endblock %}{% block page_content %}{% endblock %}\n"
				return source, template, lambda: True
			if template == "wiki_page.html":
				path = os.path.join(templates, "wiki_page.html")
			else:
				path = os.path.join(app_root, template)
			with open(path, "r") as handle:
				source = handle.read()
			mtime = os.path.getmtime(path)
			return source, path, lambda: os.path.getmtime(path) == mtime

	# frappe/utils/jinja.py get_jenv builds a SandboxedEnvironment without autoescape,
	# so compare.html inserts ghdiff's HTML as markup.
	env = Environment(loader=Loader(), autoescape=False)
	env.globals["frappe"] = frappe
	# wiki_page.html includes compare.html when form_dict.compare is set.
	return env.get_template("wiki_page.html").render(context)


class TestWikiCompareAuthorization(unittest.TestCase):
	def setUp(self):
		self.store = RevisionStore()
		_bind_store(self.store)
		frappe.session.user = "Guest"
		_set_query({})
		self.home = _page("home", 1, "wiki/home", "Home", HOME_CONTENT)
		self.private = _page("private-page", 0, "wiki/private-notes", "Private notes", PRIVATE_CONTENT)
		self.store.add(_revision(
			"rev-home-create", "home", HOME_CONTENT, "Create Wiki Page",
			"Administrator", "2020-01-01 00:00:00",
		))
		self.store.add(_revision(
			"rev-home-edit", "home", PUBLIC_EDIT_CONTENT, PUBLIC_EDIT_MESSAGE,
			PUBLIC_EDIT_OWNER, "2020-06-01 00:00:00",
		))
		self.store.add(_revision(
			"rev-private", "private-page", PRIVATE_CONTENT, PRIVATE_MESSAGE,
			PRIVATE_OWNER, "2021-03-01 00:00:00",
		))

	def _compare(self, page, compare_id, user="Guest"):
		frappe.session.user = user
		# Werkzeug gives a one-element list for a single query value; make_form_dict unwraps it.
		_set_query({"compare": [compare_id]})
		context = frappe._dict()
		writes_before = list(self.store.app_writes)
		try:
			page.get_context(context)
		except Exception as exc:
			self.assertEqual(self.store.app_writes, writes_before)
			return exc, context, None
		self.assertEqual(self.store.app_writes, writes_before)
		return None, context, _render(context)

	def _assert_hidden(self, exc, context, html, markers):
		visible = _text_of(context)
		if html is not None:
			visible += "\n" + html + "\n" + _response_text(html)
		if exc is not None:
			visible += "\n" + str(exc)
		for marker in markers:
			self.assertNotIn(marker, visible)
		self.assertIsNone(html)
		self.assertIsInstance(exc, frappe.DoesNotExistError)

	def test_guest_compare_of_another_pages_revision_is_not_found(self):
		missing_exc, missing_context, missing_html = self._compare(self.home, "rev-missing")
		exc, context, html = self._compare(self.home, "rev-private")
		self._assert_hidden(
			exc, context, html, [PRIVATE_CONTENT, PRIVATE_MESSAGE, PRIVATE_OWNER],
		)
		# A foreign id must look like a missing id. PermissionError is a 403 and
		# tells the caller the id exists; DoesNotExistError is the 404.
		self.assertIs(type(exc), type(missing_exc))
		self.assertIsInstance(missing_exc, frappe.DoesNotExistError)
		self.assertIsNone(missing_html)
		self.assertNotIn(PRIVATE_CONTENT, _text_of(missing_context))

	def test_guest_compare_without_an_older_revision_does_not_reveal_the_editor(self):
		# The private revision is older than every home revision, so the compare
		# view has no previous row to diff. The edit message and owner are still
		# rendered from the loaded revision.
		self.store.rows["rev-private"]["creation"] = "2019-01-01 00:00:00"
		self.store.rows["rev-private"]["modified"] = "2019-01-01 00:00:00"
		exc, context, html = self._compare(self.home, "rev-private")
		self._assert_hidden(
			exc, context, html, [PRIVATE_CONTENT, PRIVATE_MESSAGE, PRIVATE_OWNER],
		)

	def test_ordinary_user_compare_of_another_pages_revision_is_not_found(self):
		# Not a System Manager: role permissions on Wiki Page do not include this user.
		# allow_guest on the home page is what lets the request past verify_permission.
		exc, context, html = self._compare(
			self.home, "rev-private", user="reader@example.com",
		)
		self._assert_hidden(
			exc, context, html, [PRIVATE_CONTENT, PRIVATE_MESSAGE, PRIVATE_OWNER],
		)

	def test_compare_does_not_render_a_revision_loaded_after_the_ownership_check(self):
		# First named read of rev-home-edit belongs to the authorized home page.
		# A later read of the same id returns the private note. The response may
		# describe the first row, or refuse. It must not describe the later row.
		self.store.schedule_swap("rev-home-edit", 1, _revision(
			"rev-home-edit", "private-page", SWAPPED_CONTENT, SWAPPED_MESSAGE,
			SWAPPED_OWNER, "2020-06-01 00:00:00",
		))
		exc, context, html = self._compare(self.home, "rev-home-edit")
		visible = _text_of(context)
		if html is not None:
			visible += "\n" + _response_text(html)
		if exc is not None:
			visible += "\n" + str(exc)
		self.assertNotIn(SWAPPED_CONTENT, visible)
		self.assertNotIn(SWAPPED_MESSAGE, visible)
		self.assertNotIn(SWAPPED_OWNER, visible)
		self.assertNotIn(PRIVATE_CONTENT, visible)
		if exc is None:
			self.assertEqual(context.revision.content, PUBLIC_EDIT_CONTENT)
			self.assertEqual(context.revision.wiki_page, self.home.name)
			self.assertIn(PUBLIC_EDIT_CONTENT, _response_text(html))
			self.assertIn(PUBLIC_EDIT_MESSAGE, html)
			self.assertIn(PUBLIC_EDIT_OWNER, html)
		else:
			self.assertIsInstance(exc, frappe.DoesNotExistError)
			self.assertIsNone(html)

	def test_guest_can_compare_a_revision_of_the_authorized_page(self):
		exc, context, html = self._compare(self.home, "rev-home-edit")
		self.assertIsNone(exc)
		self.assertEqual(context.revision.content, PUBLIC_EDIT_CONTENT)
		self.assertEqual(context.revision.message, PUBLIC_EDIT_MESSAGE)
		self.assertEqual(context.revision.owner, PUBLIC_EDIT_OWNER)
		self.assertEqual(context.revision.wiki_page, self.home.name)
		self.assertIn(PUBLIC_EDIT_CONTENT, _response_text(html))
		self.assertIn(PUBLIC_EDIT_MESSAGE, html)
		self.assertIn(PUBLIC_EDIT_OWNER, html)
		self.assertNotIn(PRIVATE_CONTENT, _response_text(html))

	def test_guest_cannot_open_compare_on_a_page_that_disallows_guests(self):
		exc, context, html = self._compare(self.private, "rev-private")
		self.assertIsNone(html)
		self.assertIsInstance(exc, frappe.PermissionError)
		self.assertNotIsInstance(exc, frappe.DoesNotExistError)
		visible = _text_of(context) + "\n" + str(exc)
		self.assertNotIn(PRIVATE_CONTENT, visible)
		self.assertNotIn(PRIVATE_MESSAGE, visible)

	def test_revisions_list_stays_on_the_authorized_page(self):
		frappe.session.user = "Guest"
		_set_query({"revisions": ["1"]})
		context = frappe._dict()
		self.home.get_context(context)
		names = [row.name for row in context.revisions]
		self.assertIn("rev-home-edit", names)
		self.assertIn("rev-home-create", names)
		self.assertNotIn("rev-private", names)

		_set_query({"revisions": ["1"]})
		denied = frappe._dict()
		with self.assertRaises(frappe.PermissionError):
			self.private.get_context(denied)
		self.assertNotIn(PRIVATE_CONTENT, _text_of(denied))


if __name__ == "__main__":
	unittest.main()
