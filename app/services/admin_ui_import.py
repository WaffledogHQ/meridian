"""
Parsers for pages saved from the Adobe Analytics admin UI (issue #100).

Adobe has retired Analytics API 1.4, the only API for processing rules and
marketing channel rules. The admin UI still shows both, and each page carries
the full rule set in its HTML:

- **Processing Rules** (Report Suite Manager > Edit Settings > General >
  Processing Rules): an XML ``<rules>`` document inside an HTML comment.
- **Marketing Channel Processing Rules**: a JSON array passed to
  ``RuleSetController.createRuleSetsFromUI([...]);`` in an inline script.

These functions turn that HTML into the same row shapes Meridian archived
from API 1.4, so the listing pages and related-rules fragments work without
changes. Everything here is pure (no Flask, no cache) so it is easy to test.
"""
import json
import re
import xml.etree.ElementTree as ET
from urllib.parse import unquote


class AdminPageError(ValueError):
    """The uploaded page is not a usable admin UI page."""


# Areas that can be imported from an admin UI page. Labels are the page
# names as they appear in the Adobe admin UI.
ADMIN_PAGE_LABELS = {
    'processing_rules': 'Processing Rules',
    'channel_rules': 'Marketing Channel Processing Rules',
}

_CHANNEL_MARKER = 'RuleSetController.createRuleSetsFromUI('
# A report suite without processing rules may serve an empty <rules/>.
_RULES_XML_RE = re.compile(r'<\?xml[^>]*\?>\s*<rules\s*(?:/>|>.*?</rules>)', re.S)
# Only the channel rules page carries rulesets with a channel value (its
# "add rule set" presets do too, so an empty page is still recognised).
_CHANNEL_VALUE_KEY = '"channel_value"'
_RSID_INPUT_RE = re.compile(r'<input\b[^>]*\bid="selected_rsid"[^>]*>')
_VALUE_ATTR_RE = re.compile(r'\bvalue="([^"]*)"')
# "Save As > Webpage, Complete" writes the outer page as <name>.html and the
# Adobe frame (the page with the rules) into a <name>_files/ folder beside
# it, which the outer page loads with <iframe src="./<name>_files/...">.
_SAVED_FRAME_RE = re.compile(r'<iframe\b[^>]*\bsrc="\./([^"/]+_files/[^"]+)"', re.I)


def detect_page(html: str) -> str | None:
    """Return which area a page holds ('processing_rules' / 'channel_rules'), or None.

    The XML is checked first: the Processing Rules page also calls
    ``createRuleSetsFromUI`` (with its own rule JSON), so that marker alone
    doesn't identify the channel rules page; its rulesets' ``channel_value``
    key does.
    """
    if _RULES_XML_RE.search(html):
        return 'processing_rules'
    if _CHANNEL_MARKER in html and _CHANNEL_VALUE_KEY in html:
        return 'channel_rules'
    return None


def page_rsid(html: str) -> str | None:
    """Return the report suite ID the page was saved for, if the page says."""
    tag = _RSID_INPUT_RE.search(html)
    if not tag:
        return None
    value = _VALUE_ATTR_RE.search(tag.group(0))
    return value.group(1) if value else None


def saved_frame_path(html: str) -> str | None:
    """Return the frame file an outer "Save As" page points to, or None.

    e.g. 'rules_files/saved_resource.html' — the file name varies by browser
    and page, so it is read from the page rather than assumed.
    """
    match = _SAVED_FRAME_RE.search(html)
    return unquote(match.group(1)) if match else None


def pick_admin_page(area: str, pages: list[tuple[str, str]]) -> tuple[str | None, str | None]:
    """Choose which of several uploaded files to import for ``area``.

    A "Save As" leaves an outer page plus a folder of assets, and the user may
    upload any mix of them, so the file holding the rules is picked out here.

    Args:
        pages: (filename, html) pairs.

    Returns:
        (html, None) for the page to pass to ``import_admin_page`` — which
        still reports a wrong area or report suite — or (None, message) when
        there is nothing sensible to import.
    """
    if not pages:
        return None, "No HTML page was uploaded. Choose the saved page, or the folder saved beside it."
    found = [(name, html, detect_page(html)) for name, html in pages]

    for_area = [(name, html) for name, html, page_area in found if page_area == area]
    if len(for_area) > 1:
        names = ', '.join(name for name, _html in for_area)
        return None, (f"{len(for_area)} {ADMIN_PAGE_LABELS[area]} pages were "
                      f"uploaded ({names}). Upload one at a time.")
    if for_area:
        return for_area[0][1], None

    # Rules for the other area: let import_admin_page say which page it is.
    for _name, html, page_area in found:
        if page_area:
            return html, None

    for name, html, _page_area in found:
        frame = saved_frame_path(html)
        if frame:
            return None, (
                f"'{name}' is the outer page that Save As creates; the rules are "
                f"in '{frame}', in the folder saved beside it. Upload that file, "
                "or choose or drop the whole folder."
            )
    # Nothing recognisable: import_admin_page gives the generic message.
    return found[0][1], None


def parse_admin_page(area: str, html: str) -> list[dict]:
    """Parse a saved admin UI page into archive rows for ``area``.

    Raises:
        AdminPageError: the page holds no rules, or its layout isn't recognised.
    """
    parser = {
        'processing_rules': parse_processing_rules,
        'channel_rules': parse_channel_rules,
    }.get(area)
    if parser is None:
        raise AdminPageError(f"Admin UI import isn't supported for '{area}'.")
    try:
        rows = parser(html)
    except AdminPageError:
        raise
    except (ET.ParseError, json.JSONDecodeError, KeyError, IndexError,
            TypeError, AttributeError, ValueError) as exc:
        # The markers were found but the content inside isn't the shape we
        # know — Adobe may have changed the page.
        raise AdminPageError(
            f"The {ADMIN_PAGE_LABELS[area]} page layout wasn't recognised "
            f"({type(exc).__name__}: {exc})."
        ) from exc
    if not rows:
        raise AdminPageError(f"The {ADMIN_PAGE_LABELS[area]} page contains no rules.")
    return rows


# -- marketing channel rules ------------------------------------------------

def _snake(name: str) -> str:
    """'IsPaidSearch' -> 'is_paid_search', 'PageQSParam' -> 'page_qs_param'."""
    s = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1_\2', name)
    s = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s)
    return s.lower()


def parse_channel_rules(html: str) -> list[dict]:
    """Extract marketing channel rulesets in the API 1.4 row shape.

    The page also defines ``RuleSetTemplates.set(...)`` entries (the "add
    rule set" presets with null IDs); only the ``createRuleSetsFromUI``
    argument holds the report suite's own rules.
    """
    start = html.find(_CHANNEL_MARKER)
    if start == -1:
        raise AdminPageError("No marketing channel rules found in the page.")
    # raw_decode reads one JSON value starting at an offset and ignores
    # whatever follows it (here the closing ");").
    rulesets, _end = json.JSONDecoder().raw_decode(html, start + len(_CHANNEL_MARKER))

    rows = []
    for ruleset in rulesets:
        value = ruleset['channel_value']
        rows.append({
            'ruleset_id': int(ruleset['ruleset_id']),
            'channel_id': int(ruleset['channel_id']),
            # A ruleset with a single condition may have no junction.
            'junction': (ruleset['junction'] or '').lower(),
            'channel_value': {
                'type': _snake(value['type']),
                'id': value['id'] or '0',
                'query_string_parameter': value['qs_var'] or '',
            },
            'rules': [_channel_rule(rule) for rule in ruleset['rules']],
        })
    return rows


def _channel_rule(rule: dict) -> dict:
    attribute = rule['hit_attribute']
    attribute_type = _snake(attribute['type'])
    # Referrer hit attributes flagged {"override": {"type": true}} (the
    # external referrer, e.g. ReferringDomain, ReferringURL) were named
    # 'external_...' by API 1.4. Without the flag the plain name is kept
    # (ReferringURL -> referring_url), as it is for channel values.
    if (attribute.get('override') or {}).get('type'):
        attribute_type = f'external_{attribute_type}'
    return {
        'rule_id': int(rule['rule_id']),
        'hit_attribute': {
            'type': attribute_type,
            # API 1.4 left this out; the admin UI has it (the eVar number
            # for an 'evar' hit attribute, '0' otherwise).
            'id': attribute['id'] or '0',
            'query_string_parameter': attribute['qs_var'] or '',
        },
        'operator': _snake(rule['operator']),
        'matches': rule['matches'],
    }


# -- processing rules -------------------------------------------------------
#
# The XML is a tree; API 1.4 returned each rule as plain-text lines. The
# helpers below rebuild that text, e.g.
#
#   <if ui-hint="top-level-if"><condition><and>
#     <not><isset><source><evar20/></source></isset></not>
#   </and></condition><then><evar20><pagename/></evar20></then></if>
#
# becomes rules "if evar20 isnotset" and actions
# "overwrite value of evar20 with pagename".

def parse_processing_rules(html: str) -> list[dict]:
    """Extract processing rules in the API 1.4 row shape.

    Template rules (e.g. Video Reporting) have no conditions or actions of
    their own and weren't returned by API 1.4, so they are skipped.
    """
    match = _RULES_XML_RE.search(html)
    if not match:
        raise AdminPageError("No processing rules XML found in the page.")
    root = ET.fromstring(match.group(0))

    rows = []
    for rule in root.findall('rule'):
        if rule.find('template') is not None:
            continue
        conditions, match_on, actions = [], '', []
        for node in rule:
            if node.tag in ('title', 'comment'):
                continue
            if node.tag != 'if':
                # Unconditional action directly under <rule>,
                # e.g. <evar96><user_agent/></evar96>.
                actions.append(_action(node))
            elif node.get('ui-hint') == 'top-level-if':
                predicates, match_on = _condition(node.find('condition'), quote_single=True)
                conditions = [f"if {p}" for p in predicates]
                actions.extend(_then_lines(node.find('then')))
            else:
                actions.extend(_set_action_if(node))
        rows.append({
            'ruleNum': len(rows) + 1,
            'title': rule.findtext('title') or '',
            'rules': '\n'.join(conditions),
            'matchOn': match_on,
            'actions': '\n'.join(actions),
            'comment': rule.findtext('comment') or '',
        })
    return rows


def _operand(el: ET.Element) -> str:
    """<query_var.page_url.cid/> -> "page_url_query 'cid'", <evar5/> -> 'evar5'."""
    match = re.fullmatch(r'query_var\.page_url\.(.+)', el.tag)
    return f"page_url_query '{match.group(1)}'" if match else el.tag


def _predicate(p: ET.Element, quote_single: bool) -> str:
    # A negated test is wrapped in <not>. API 1.4 wrote the negation as one
    # word ("isnotset"), so the others follow suit: "notequals",
    # "notstartswith", "notcontains", "notendswith".
    negate = p.tag == 'not'
    if negate:
        p = p[0]
    source = _operand(p.find('source')[0])
    if p.tag == 'isset':
        return f"{source} {'isnotset' if negate else 'isset'}"
    operator = f"not{p.tag}" if negate else p.tag
    values = [v.text or '' for v in p.find('anyof').findall('value')]
    # API 1.4 quoted a single value in top-level conditions but listed
    # values as "any of (...)" everywhere else.
    if len(values) == 1 and quote_single:
        return f"{source} {operator} '{values[0]}'"
    return f"{source} {operator} any of ({', '.join(values)})"


def _condition(condition: ET.Element, quote_single: bool) -> tuple[list[str], str]:
    group = condition[0]  # <and> or <or>
    predicates = [_predicate(p, quote_single) for p in group]
    match_on = '' if len(predicates) < 2 else ('All' if group.tag == 'and' else 'Any')
    return predicates, match_on


def _action(el: ET.Element) -> str:
    target = el.tag
    children = list(el)
    if not children:
        return f"overwrite value of {target} with custom value '{el.text or ''}'"
    first = children[0]
    if first.tag == 'count':
        if len(first):  # event counted from a variable: <count><contextdata.x/></count>
            return f"set {target} to {_operand(first[0])}"
        return f"set {target} to custom value '{first.text or ''}'"
    if first.tag == 'join':
        # No API 1.4 sample of this action exists, so the wording is our own.
        parts = [_operand(v[0]) if len(v) else f"'{v.text or ''}'"
                 for v in first.findall('value')]
        delimiter = first.findtext('delim') or ''
        return (f"overwrite value of {target} with concatenate({', '.join(parts)}) "
                f"delimited by '{delimiter}'")
    if first.tag == 'null':
        return f"delete value of {target}"
    return f"overwrite value of {target} with {_operand(first)}"


def _then_lines(then: ET.Element) -> list[str]:
    lines = []
    for child in then:
        if child.tag == 'if':
            lines.extend(_set_action_if(child))
        else:
            lines.append(_action(child))
    return lines


def _set_action_if(node: ET.Element) -> list[str]:
    """A conditional action inside a rule: "if <condition>, then <action>"."""
    predicates, _match_on = _condition(node.find('condition'), quote_single=False)
    condition = ' or '.join(predicates)
    return [f"if {condition}, then {action}" for action in _then_lines(node.find('then'))]
