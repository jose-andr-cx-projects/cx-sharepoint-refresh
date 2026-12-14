import base64
from datetime import datetime
import html
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

import markdown

SITE = os.environ['ATLASSIAN_SITE'].rstrip('/')
EMAIL = os.environ['ATLASSIAN_EMAIL']
TOKEN = os.environ['ATLASSIAN_API_TOKEN']
SPACE_KEY = os.environ['CONFLUENCE_SPACE_KEY'].strip()
MODE = os.environ['PUBLISH_MODE']

if urlparse(SITE).scheme != 'https':
    raise RuntimeError('ATLASSIAN_SITE must begin with https://')
if SPACE_KEY != 'cex':
    raise RuntimeError('Expected lowercase Confluence space key cex')
if MODE not in ('validate', 'publish'):
    raise RuntimeError('Invalid PUBLISH_MODE')


def api(method, path, payload=None):
    if not path.startswith('/wiki/'):
        raise RuntimeError('Only Confluence API paths are allowed')
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    secret = base64.b64encode(f'{EMAIL}:{TOKEN}'.encode()).decode()
    req = Request(
        SITE + path,
        data=data,
        method=method,
        headers={
            'Authorization': 'Basic ' + secret,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
    )
    try:
        with urlopen(req, timeout=40) as response:
            body = response.read()
            return json.loads(body) if body else {}
    except HTTPError as exc:
        raise RuntimeError(
            f'Confluence {method} failed (HTTP {exc.code}) at {path.split("?")[0]}'
        ) from None


def all_results(path):
    results = []
    while path:
        response = api('GET', path)
        results.extend(response.get('results', []))
        next_path = response.get('_links', {}).get('next')
        if next_path and next_path.startswith('https://'):
            parsed = urlparse(next_path)
            if parsed.netloc != urlparse(SITE).netloc:
                raise RuntimeError('Unexpected pagination domain')
            next_path = parsed.path + ('?' + parsed.query if parsed.query else '')
        path = next_path
    return results


# Exact-key lookup avoids accepting a misleading first listing result.
direct = api('GET', '/wiki/rest/api/space/' + quote(SPACE_KEY, safe=''))
print('Direct space key:', direct.get('key'))
print('Direct space ID:', direct.get('id'))
# Bitbucket read-only validation found all four pages in the observed space.
EXPECTED_SPACE_ID = '68452354'
if not direct.get('id'):
    raise RuntimeError('Confluence space ID is missing')
space_id = str(direct['id'])
if space_id != EXPECTED_SPACE_ID:
    raise RuntimeError('Unexpected Confluence space ID; stopping')

targets = {
    'SP-Refresh - Project Management': [
        'project_overview.md',  # Executive view; detailed registers remain versioned in Bitbucket.
    ],
    'SP-Refresh - Discovery and Content Audit': ['discovery_executive.md'],
    'SP-Refresh - Experience and Content Design': ['experience_design_executive.md'],
    'SP-Refresh - Stakeholder Playbacks': ['scoping_playback.md'],
}


# Executive projection review gate: check before any remote writes.
def check_projection_review():
    review = json.loads(Path('delivery/executive-projection-review.json').read_text(encoding='utf-8'))
    expected = {'README.md', 'delivery/next-steps.md'} | {
        'docs/' + name for names in targets.values() for name in names
    }
    entries = review['files']
    if set(entries) != expected:
        raise RuntimeError('Executive projection review must cover README, delivery brief and all four projections')
    for path in sorted(expected):
        entry = entries[path]
        if entry.get('outcome') not in ('updated', 'no-impact', 'reviewed') or not entry.get('rationale', '').strip():
            raise RuntimeError(f'Missing executive impact assessment: {path}')
        data = Path(path).read_bytes()
        # Git blob digest is portable across the staging and destination repositories.
        digest = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
        if entry.get('blob_sha') != digest:
            raise RuntimeError(f'Stale executive projection review: {path}; reconcile and renew review before publishing')
        if path.startswith('docs/'):
            date = re.search(r'(?m)^Last updated: (.+)$', data.decode('utf-8'))
            print(f'Projection reviewed: {path}; date={date.group(1) if date else "missing"}; outcome={entry["outcome"]}')
    readme = Path('README.md').read_text(encoding='utf-8')
    brief = Path('delivery/next-steps.md').read_text(encoding='utf-8')
    readme_dates = re.findall(r'(?m)^## Current status — (.+)$', readme)
    brief_dates = re.findall(r'(?m)^\*\*As at:\*\* (.+?)[ \t]*$', brief)
    if len(readme_dates) != 1 or len(brief_dates) != 1 or readme_dates[0].strip() != brief_dates[0].strip():
        raise RuntimeError('README current status date must match delivery brief As at date')
    print('README status date matches delivery brief:', readme_dates[0])
    print('Executive projection alignment review passed (snapshot integrity; semantic review remains human).')


check_projection_review()

def find_unique(title):
    # Controlled rename of the existing approved page, not a new target.
    # Accept either title on that exact page so validation and reruns are safe.
    if title == 'SP-Refresh - Stakeholder Playbacks':
        page = api('GET', '/wiki/api/v2/pages/1575845898')
        if (str(page.get('id')) != '1575845898'
                or str(page.get('spaceId')) != space_id
                or page.get('status') != 'current'
                or page.get('title') not in (
                    'SP-Refresh - Scoping Playback', title)):
            raise RuntimeError('Stakeholder Playbacks page identity mismatch; stopping')
        # Ensure the desired title is not already used by another current page.
        items = all_results('/wiki/api/v2/pages?' + urlencode({
            'space-id': space_id, 'title': title, 'status': 'current', 'limit': 100,
        }))
        if any(item.get('title') == title and str(item.get('id')) != '1575845898'
               for item in items):
            raise RuntimeError('Stakeholder Playbacks title collision; stopping')
        return page
    items = all_results('/wiki/api/v2/pages?' + urlencode({
        'space-id': space_id,
        'title': title,
        'status': 'current',
        'limit': 100,
    }))
    matches = [item for item in items if item.get('title') == title]
    if len(matches) != 1:
        raise RuntimeError(
            f'Expected one existing page named {title!r}; found {len(matches)}. No changes made.'
        )
    return matches[0]


def render(filenames):
    sections = []
    dates = []
    for filename in filenames:
        path = Path('docs') / filename
        if not path.is_file():
            raise RuntimeError(f'Missing source document {path}')
        source = path.read_text(encoding='utf-8')
        # Use the latest source-document update for the Confluence page date.
        # Search only the document header, not dates in historical evidence.
        header = source.split('\n## ', 1)[0]
        matches = re.findall(r'(?m)^Last updated:[ \t]*(.+?)[ \t]*$', header)
        if len(matches) != 1:
            raise RuntimeError(f'Expected one Last updated field in {path}')
        try:
            dates.append(datetime.strptime(matches[0].strip(), '%d %B %Y').date())
        except ValueError as exc:
            raise RuntimeError(f'Invalid Last updated date in {path}: {matches[0]}') from exc
        # Official-only publishing boundary: reject collaboration-only references.
        # Run in BOTH validation and publication, before any Confluence writes.
        prohibited = re.search(
            r'(?i)github|collaboration mirror|collaboration workspace|'
            r'github[ ]*[→-][ ]*bitbucket',
            source,
        )
        if prohibited:
            raise RuntimeError(
                f'Official publishing content check failed in {path}: '
                f'found {prohibited.group(0)!r}. '
                'Remove unofficial workflow references before publishing.'
            )
        # Avoid broken repository-relative Markdown links in Confluence.
        source = re.sub(r'\[([^\]]+)\]\((?:\.\./)?docs/[^)]+\.md\)', r'\1', source)
        source = re.sub(r'\[([^\]]+)\]\([a-zA-Z0-9_./-]+\.md\)', r'\1', source)
        sections.append(markdown.markdown(source, extensions=['tables'], output_format='xhtml'))
    newest = max(dates)
    date_display = f'{newest.day} {newest.strftime("%B %Y")}'
    # A single authoritative page-level date; section dates remain intact.
    return (
        f'<p><strong>Page last updated: {html.escape(date_display)}</strong></p>'
        + '\n<hr/>\n'.join(sections)
    )


# Content coverage regression gate: a successful transfer must also include
# the active project-management narrative. Keep this check in both modes.
required_project_management_sections = (
    'Current sprint objectives',
    'Post-implementation plan',
    'Closure acceptance criteria',
)
project_management_source = Path('docs/project_overview.md').read_text(encoding='utf-8')
for heading in required_project_management_sections:
    if not re.search(r'(?m)^#{2,3} ' + re.escape(heading) + r'(?:[ \t]|$)', project_management_source):
        raise RuntimeError(f'Project Management content coverage failed: missing {heading}')
print('Project Management content coverage passed: sprint, post-implementation, closure.')

# Resolve all targets and source documents before any writes.
resolved = [(title, find_unique(title), render(names)) for title, names in targets.items()]
for title, page, body in resolved:
    print(f'OK: {title} (page ID {page["id"]}; HTML {len(body)} chars)')

if MODE == 'validate':
    print('READ-ONLY VALIDATION PASSED — no pages created or updated.')
else:
    # Validation succeeded; publishing still requires explicit approval.
    if os.environ.get('CONFLUENCE_TARGETS_APPROVED') != 'true':
        raise RuntimeError('Publishing blocked: explicit approval required')
    # Publishing replaces the full body of each existing Confluence page.
    for title, page, body in resolved:
        current = api('GET', f'/wiki/api/v2/pages/{page["id"]}?body-format=storage')
        if str(current.get('spaceId')) != space_id or current.get('title') != page.get('title'):
            raise RuntimeError(f'Page identity changed for {title}; stopping')
        version = current['version']['number']
        commit = html.escape(os.environ.get('BITBUCKET_COMMIT', 'unknown'))
        footer = (
            '<hr/><p>Generated from CX SharePoint Refresh Markdown; '
            f'Bitbucket commit: {commit}. '
            'Review status remains as marked in source documents.</p>'
        )
        payload = {
            'id': str(page['id']),
            'spaceId': space_id,
            'status': 'current',
            'title': title,
            'body': {'representation': 'storage', 'value': body + footer},
            'version': {
                'number': version + 1,
                'message': 'Sync from controlled project Markdown',
            },
        }
        api('PUT', f'/wiki/api/v2/pages/{page["id"]}', payload)
        print(f'UPDATED: {title} (page ID {page["id"]})')
    print('Four existing pages updated; no Jira operations performed.')
, readme)
    brief_dates = re.findall(r'(?m)^\*\*As at:\*\* (.+?)\s* (snapshot integrity; semantic review remains human).')


check_projection_review()

def find_unique(title):
    # Controlled rename of the existing approved page, not a new target.
    # Accept either title on that exact page so validation and reruns are safe.
    if title == 'SP-Refresh - Stakeholder Playbacks':
        page = api('GET', '/wiki/api/v2/pages/1575845898')
        if (str(page.get('id')) != '1575845898'
                or str(page.get('spaceId')) != space_id
                or page.get('status') != 'current'
                or page.get('title') not in (
                    'SP-Refresh - Scoping Playback', title)):
            raise RuntimeError('Stakeholder Playbacks page identity mismatch; stopping')
        # Ensure the desired title is not already used by another current page.
        items = all_results('/wiki/api/v2/pages?' + urlencode({
            'space-id': space_id, 'title': title, 'status': 'current', 'limit': 100,
        }))
        if any(item.get('title') == title and str(item.get('id')) != '1575845898'
               for item in items):
            raise RuntimeError('Stakeholder Playbacks title collision; stopping')
        return page
    items = all_results('/wiki/api/v2/pages?' + urlencode({
        'space-id': space_id,
        'title': title,
        'status': 'current',
        'limit': 100,
    }))
    matches = [item for item in items if item.get('title') == title]
    if len(matches) != 1:
        raise RuntimeError(
            f'Expected one existing page named {title!r}; found {len(matches)}. No changes made.'
        )
    return matches[0]


def render(filenames):
    sections = []
    dates = []
    for filename in filenames:
        path = Path('docs') / filename
        if not path.is_file():
            raise RuntimeError(f'Missing source document {path}')
        source = path.read_text(encoding='utf-8')
        # Use the latest source-document update for the Confluence page date.
        # Search only the document header, not dates in historical evidence.
        header = source.split('\n## ', 1)[0]
        matches = re.findall(r'(?m)^Last updated:[ \t]*(.+?)[ \t]*$', header)
        if len(matches) != 1:
            raise RuntimeError(f'Expected one Last updated field in {path}')
        try:
            dates.append(datetime.strptime(matches[0].strip(), '%d %B %Y').date())
        except ValueError as exc:
            raise RuntimeError(f'Invalid Last updated date in {path}: {matches[0]}') from exc
        # Official-only publishing boundary: reject collaboration-only references.
        # Run in BOTH validation and publication, before any Confluence writes.
        prohibited = re.search(
            r'(?i)github|collaboration mirror|collaboration workspace|'
            r'github[ ]*[→-][ ]*bitbucket',
            source,
        )
        if prohibited:
            raise RuntimeError(
                f'Official publishing content check failed in {path}: '
                f'found {prohibited.group(0)!r}. '
                'Remove unofficial workflow references before publishing.'
            )
        # Avoid broken repository-relative Markdown links in Confluence.
        source = re.sub(r'\[([^\]]+)\]\((?:\.\./)?docs/[^)]+\.md\)', r'\1', source)
        source = re.sub(r'\[([^\]]+)\]\([a-zA-Z0-9_./-]+\.md\)', r'\1', source)
        sections.append(markdown.markdown(source, extensions=['tables'], output_format='xhtml'))
    newest = max(dates)
    date_display = f'{newest.day} {newest.strftime("%B %Y")}'
    # A single authoritative page-level date; section dates remain intact.
    return (
        f'<p><strong>Page last updated: {html.escape(date_display)}</strong></p>'
        + '\n<hr/>\n'.join(sections)
    )


# Content coverage regression gate: a successful transfer must also include
# the active project-management narrative. Keep this check in both modes.
required_project_management_sections = (
    'Current sprint objectives',
    'Post-implementation plan',
    'Closure acceptance criteria',
)
project_management_source = Path('docs/project_overview.md').read_text(encoding='utf-8')
for heading in required_project_management_sections:
    if not re.search(r'(?m)^#{2,3} ' + re.escape(heading) + r'(?:[ \t]|$)', project_management_source):
        raise RuntimeError(f'Project Management content coverage failed: missing {heading}')
print('Project Management content coverage passed: sprint, post-implementation, closure.')

# Resolve all targets and source documents before any writes.
resolved = [(title, find_unique(title), render(names)) for title, names in targets.items()]
for title, page, body in resolved:
    print(f'OK: {title} (page ID {page["id"]}; HTML {len(body)} chars)')

if MODE == 'validate':
    print('READ-ONLY VALIDATION PASSED — no pages created or updated.')
else:
    # Validation succeeded; publishing still requires explicit approval.
    if os.environ.get('CONFLUENCE_TARGETS_APPROVED') != 'true':
        raise RuntimeError('Publishing blocked: explicit approval required')
    # Publishing replaces the full body of each existing Confluence page.
    for title, page, body in resolved:
        current = api('GET', f'/wiki/api/v2/pages/{page["id"]}?body-format=storage')
        if str(current.get('spaceId')) != space_id or current.get('title') != page.get('title'):
            raise RuntimeError(f'Page identity changed for {title}; stopping')
        version = current['version']['number']
        commit = html.escape(os.environ.get('BITBUCKET_COMMIT', 'unknown'))
        footer = (
            '<hr/><p>Generated from CX SharePoint Refresh Markdown; '
            f'Bitbucket commit: {commit}. '
            'Review status remains as marked in source documents.</p>'
        )
        payload = {
            'id': str(page['id']),
            'spaceId': space_id,
            'status': 'current',
            'title': title,
            'body': {'representation': 'storage', 'value': body + footer},
            'version': {
                'number': version + 1,
                'message': 'Sync from controlled project Markdown',
            },
        }
        api('PUT', f'/wiki/api/v2/pages/{page["id"]}', payload)
        print(f'UPDATED: {title} (page ID {page["id"]})')
    print('Four existing pages updated; no Jira operations performed.')
, brief)
    if len(readme_dates) != 1 or len(brief_dates) != 1 or readme_dates[0].strip() != brief_dates[0].strip():
        raise RuntimeError('README current status date must match delivery brief As at date')
    print('README status date matches delivery brief:', readme_dates[0])
    print('Executive projection alignment review passed (snapshot integrity; semantic review remains human).')


check_projection_review()

def find_unique(title):
    # Controlled rename of the existing approved page, not a new target.
    # Accept either title on that exact page so validation and reruns are safe.
    if title == 'SP-Refresh - Stakeholder Playbacks':
        page = api('GET', '/wiki/api/v2/pages/1575845898')
        if (str(page.get('id')) != '1575845898'
                or str(page.get('spaceId')) != space_id
                or page.get('status') != 'current'
                or page.get('title') not in (
                    'SP-Refresh - Scoping Playback', title)):
            raise RuntimeError('Stakeholder Playbacks page identity mismatch; stopping')
        # Ensure the desired title is not already used by another current page.
        items = all_results('/wiki/api/v2/pages?' + urlencode({
            'space-id': space_id, 'title': title, 'status': 'current', 'limit': 100,
        }))
        if any(item.get('title') == title and str(item.get('id')) != '1575845898'
               for item in items):
            raise RuntimeError('Stakeholder Playbacks title collision; stopping')
        return page
    items = all_results('/wiki/api/v2/pages?' + urlencode({
        'space-id': space_id,
        'title': title,
        'status': 'current',
        'limit': 100,
    }))
    matches = [item for item in items if item.get('title') == title]
    if len(matches) != 1:
        raise RuntimeError(
            f'Expected one existing page named {title!r}; found {len(matches)}. No changes made.'
        )
    return matches[0]


def render(filenames):
    sections = []
    dates = []
    for filename in filenames:
        path = Path('docs') / filename
        if not path.is_file():
            raise RuntimeError(f'Missing source document {path}')
        source = path.read_text(encoding='utf-8')
        # Use the latest source-document update for the Confluence page date.
        # Search only the document header, not dates in historical evidence.
        header = source.split('\n## ', 1)[0]
        matches = re.findall(r'(?m)^Last updated:[ \t]*(.+?)[ \t]*$', header)
        if len(matches) != 1:
            raise RuntimeError(f'Expected one Last updated field in {path}')
        try:
            dates.append(datetime.strptime(matches[0].strip(), '%d %B %Y').date())
        except ValueError as exc:
            raise RuntimeError(f'Invalid Last updated date in {path}: {matches[0]}') from exc
        # Official-only publishing boundary: reject collaboration-only references.
        # Run in BOTH validation and publication, before any Confluence writes.
        prohibited = re.search(
            r'(?i)github|collaboration mirror|collaboration workspace|'
            r'github[ ]*[→-][ ]*bitbucket',
            source,
        )
        if prohibited:
            raise RuntimeError(
                f'Official publishing content check failed in {path}: '
                f'found {prohibited.group(0)!r}. '
                'Remove unofficial workflow references before publishing.'
            )
        # Avoid broken repository-relative Markdown links in Confluence.
        source = re.sub(r'\[([^\]]+)\]\((?:\.\./)?docs/[^)]+\.md\)', r'\1', source)
        source = re.sub(r'\[([^\]]+)\]\([a-zA-Z0-9_./-]+\.md\)', r'\1', source)
        sections.append(markdown.markdown(source, extensions=['tables'], output_format='xhtml'))
    newest = max(dates)
    date_display = f'{newest.day} {newest.strftime("%B %Y")}'
    # A single authoritative page-level date; section dates remain intact.
    return (
        f'<p><strong>Page last updated: {html.escape(date_display)}</strong></p>'
        + '\n<hr/>\n'.join(sections)
    )


# Content coverage regression gate: a successful transfer must also include
# the active project-management narrative. Keep this check in both modes.
required_project_management_sections = (
    'Current sprint objectives',
    'Post-implementation plan',
    'Closure acceptance criteria',
)
project_management_source = Path('docs/project_overview.md').read_text(encoding='utf-8')
for heading in required_project_management_sections:
    if not re.search(r'(?m)^#{2,3} ' + re.escape(heading) + r'(?:[ \t]|$)', project_management_source):
        raise RuntimeError(f'Project Management content coverage failed: missing {heading}')
print('Project Management content coverage passed: sprint, post-implementation, closure.')

# Resolve all targets and source documents before any writes.
resolved = [(title, find_unique(title), render(names)) for title, names in targets.items()]
for title, page, body in resolved:
    print(f'OK: {title} (page ID {page["id"]}; HTML {len(body)} chars)')

if MODE == 'validate':
    print('READ-ONLY VALIDATION PASSED — no pages created or updated.')
else:
    # Validation succeeded; publishing still requires explicit approval.
    if os.environ.get('CONFLUENCE_TARGETS_APPROVED') != 'true':
        raise RuntimeError('Publishing blocked: explicit approval required')
    # Publishing replaces the full body of each existing Confluence page.
    for title, page, body in resolved:
        current = api('GET', f'/wiki/api/v2/pages/{page["id"]}?body-format=storage')
        if str(current.get('spaceId')) != space_id or current.get('title') != page.get('title'):
            raise RuntimeError(f'Page identity changed for {title}; stopping')
        version = current['version']['number']
        commit = html.escape(os.environ.get('BITBUCKET_COMMIT', 'unknown'))
        footer = (
            '<hr/><p>Generated from CX SharePoint Refresh Markdown; '
            f'Bitbucket commit: {commit}. '
            'Review status remains as marked in source documents.</p>'
        )
        payload = {
            'id': str(page['id']),
            'spaceId': space_id,
            'status': 'current',
            'title': title,
            'body': {'representation': 'storage', 'value': body + footer},
            'version': {
                'number': version + 1,
                'message': 'Sync from controlled project Markdown',
            },
        }
        api('PUT', f'/wiki/api/v2/pages/{page["id"]}', payload)
        print(f'UPDATED: {title} (page ID {page["id"]})')
    print('Four existing pages updated; no Jira operations performed.')
