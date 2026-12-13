"""Local web jobs. Query construction, paging, conversion and file filtering use the CLI libraries."""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
from copy import deepcopy
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from elasticsearch import NotFoundError

import ElasticExporter as engine
import ElasticExporterCLI as cli
import ElasticExporterSettings as config
import FilterExport
from WebQuery import compile_query


class InputError(ValueError):
  pass


def index_name(value):
  if not isinstance(value, str) or not re.fullmatch(r'[\w@.*?][\w@.*?+-]{0,252}', value) or value in ('.', '..'):
    raise InputError('Enter an index name or wildcard, not a path or URL.')
  return value


def filename(value):
  if (not isinstance(value, str) or not re.fullmatch(r'[\w-][\w. -]{0,95}', value)
      or value.endswith(('.', ' ')) or value.split('.')[0].upper() in
      {'CON','PRN','AUX','NUL', *(f'COM{i}' for i in range(1,10)), *(f'LPT{i}' for i in range(1,10))}):
    raise InputError('Use a short file name without directory separators or reserved names.')
  return value


def inside(root, *parts):
  path = root.joinpath(*parts)
  if root not in path.parents or path.resolve() != path or any(p in ('.', '..') for p in parts):
    raise InputError('Output is not a regular path beneath the export folder.')
  return path


def short(value, limit=1024):
  if not isinstance(value, str) or len(value) > limit or '\x00' in value:
    raise InputError('Invalid text input.')
  return value.strip()


def lines(values):
  if not isinstance(values, list) or len(values) > 100:
    raise InputError('Use at most 100 filter lines.')
  return [short(v) for v in values]


def count(es, index, query):
  answer = es.count(index=index, query=query)
  if answer.get('_shards', {}).get('failed'):
    raise RuntimeError('Partial count')
  return int(answer['count'])


def concrete_indices(es, index):
  try:
    return sorted(index_name(n) for n in es.indices.get(index=index).keys())
  except NotFoundError as exc:
    raise InputError('No index matches %s.' % index) from exc


def number_of(es, index, query):
  try:
    return count(es, index, query)
  except NotFoundError as exc:
    raise InputError('No index matches %s.' % index) from exc


@contextmanager
def output_lock(directory):
  # SQLite's OS lock also releases after a crash on Windows; a stale lock file must not defeat resume.
  if any(p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1 for p in directory.iterdir()):
    raise InputError('Unsafe entry in output folder.')
  with closing(sqlite3.connect(directory/'.writer.sqlite', timeout=0)) as guard:
    try:
      guard.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as exc:
      raise InputError('Output folder is busy or not writable.') from exc
    yield


class Jobs:
  def __init__(self, settings):
    self.settings = settings
    self.root = Path(settings['backup_folder']).resolve()
    self.lock = threading.RLock()
    self.active = threading.Lock()
    self.previews = {}
    self.jobs = {}
    self.files = {}
    # Credentials live in this process only: never written to disk, dropped on disconnect/restart.
    self.session = None
    if settings.get('es') is not None:
      self._remember(settings['es'], os.getenv('ELASTICSEARCH_URL', ''), os.getenv('ELASTICSEARCH_USERNAME') or '', 'injected')

  def _remember(self, client, url, username, source, info=None):
    cluster = (info or {}).get('cluster_name', '')
    version = ((info or {}).get('version') or {}).get('number', '')
    self.session = dict(client=client, url=url, username=username, cluster=cluster, version=version, source=source)

  def es(self):
    with self.lock:
      if self.session is None:
        self._connect_env()
      if self.session is None:
        raise InputError('Connect to Elasticsearch first.')
      return self.session['client']

  def _connect_env(self):
    """A populated .env still works with no form: the CLI and browser share one settings file.
    No network call here, so startup stays instant and an unreachable cluster is not a crash."""
    if not os.getenv('ELASTICSEARCH_URL'):
      return
    try:
      client = config.create_client()
    except Exception:
      return  # Unreachable or rejected .env must not crash startup; the form is the fallback.
    self._remember(client, os.getenv('ELASTICSEARCH_URL', ''), os.getenv('ELASTICSEARCH_USERNAME') or '', '.env')

  def session_state(self):
    with self.lock:
      if self.session is None:
        self._connect_env()  # .env is read once, on first look; no network until it is used.
      if self.session is None:
        return {'connected': False, 'env_url': os.getenv('ELASTICSEARCH_URL') or ''}
      return {'connected': True, 'url': self.session['url'], 'username': self.session['username'],
              'cluster': self.session['cluster'], 'version': self.session['version'], 'source': self.session['source']}

  def connect(self, data):
    url = short(data.get('url'), 500).rstrip('/')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.query or parsed.fragment
        or parsed.path not in ('', '/') or '@' in parsed.netloc):
      raise InputError('Enter a bare URL like https://host:9200, without a path or trailing query.')
    username = short(data.get('username') or '', 200) or None
    password = data.get('password') or ''
    if not isinstance(password, str) or len(password) > 500 or '\x00' in password:
      raise InputError('Invalid password.')
    if bool(username) != bool(password):
      raise InputError('Fill both username and password, or leave both empty.')
    with self.lock:
      if self.active.locked() or self.session is not None and any(j['state'] == 'running' for j in self.jobs.values()):
        raise InputError('An export is running. Wait for it to finish before switching cluster.')
      client = None
      try:
        client = config.make_client(url, username, password)
        info = client.info()
        version = info.get('version') if hasattr(info, 'get') else None
        if not isinstance(version, dict) or not version.get('number'):
          raise InputError('%s did not answer as Elasticsearch.' % parsed.hostname)
      except Exception as exc:
        if client is not None:
          closer = getattr(client, 'close', None)
          if callable(closer):
            closer()
        if isinstance(exc, InputError):
          detail = str(exc)
        elif isinstance(exc, OSError):
          # The request is made by this server, not the browser: the cluster must be reachable here.
          detail = ('unreachable from this machine (%s) — start the exporter on a host that can reach it'
                    % (exc.strerror or type(exc).__name__))
        else:
          detail = (str(exc).splitlines() or [''])[0][:200] or type(exc).__name__
        raise InputError('Cannot use %s: %s' % (parsed.hostname, detail)) from exc
      self.previews.clear()  # Counts belong to the previous cluster; never reuse them.
      self._remember(client, url, username or '', 'form',
                     {'cluster_name': info.get('cluster_name', ''), 'version': version})
      return self.session_state()

  def disconnect(self):
    with self.lock:
      if self.session is not None and self.session['source'] == 'form':
        closer = getattr(self.session['client'], 'close', None)
        if callable(closer):
          try:
            closer()
          except Exception:
            pass
      self.session = None
      self.previews.clear()
      return {'connected': False}

  def defaults(self):
    return {k: self.settings[k] for k in ('index_name','output_name','output_format','timestamp','local_utc_offset','export_utc_offset','page_size','page_delay','request_timeout','pit_keepalive','resume','TimeSeries')}

  def preview(self, data):
    index = index_name(data.get('index'))
    slug = re.sub(r'[^\w.-]', '-', index.replace('*','all').replace('?','one')).strip('. ')[:90] or 'index'
    name = filename(data.get('name') or self.settings.get('output_name') or slug)
    if name.lower() == 'all':
      name = 'all-documents'  # all.checksums is the aggregate manifest, not a group file.
    folder = filename(data['folder']) if data.get('folder') else 'exports'
    fmt = data.get('format') or self.settings['output_format']
    if fmt not in ('csv','json') or type(data.get('split', False)) is not bool:
      raise InputError('Invalid format or index mode.')
    s: dict[str, Any] = dict(self.settings, es=self.es(), index_name=index, query_filter={'bool': {'filter': [{'match_all': {}}]}}, output_name=name,
             FileNameOther=name, NoGroup=False, debug=False, **{'export-csv': fmt == 'csv'})
    advanced = data.get('advanced', {})
    if not isinstance(advanced, dict) or set(advanced) - {'page_size','request_timeout','page_delay','local_utc_offset','export_utc_offset','timestamp','pit_keepalive','TimeSeries','resume'}:
      raise InputError('Unknown advanced setting.')
    for key, value in advanced.items():
      if key in ('TimeSeries','resume'):
        ok = type(value) is bool
      elif key == 'timestamp':
        ok = isinstance(value, str) and bool(re.fullmatch(r'[\w@.-]{1,255}', value))
      elif key == 'pit_keepalive':
        ok = isinstance(value, str) and bool(re.fullmatch(r'[1-9][0-9]{0,4}(ms|s|m|h|d)', value))
      else:
        low, high = {'page_size':(100,10000),'request_timeout':(1,3600),'page_delay':(0,60), 'local_utc_offset':(-14,14),'export_utc_offset':(-14,14)}[key]
        ok = type(value) in ((int,) if key in ('page_size','request_timeout') else (float,int)) and low <= value <= high
      if not ok:
        raise InputError('Invalid value for ' + key)
      s[key] = value
    start, end = (short(data.get(k, ''), 64) or None for k in ('start','end'))
    opts = {'--filter':lines(data.get('include', [])), '--exclude-filter':lines(data.get('exclude', [])),
            '--filter-logic':short(data.get('logic','and'), 8), '--start':start, '--end':end,
            '--fields':short(data['fields'], 8192) if data.get('fields') is not None else None}
    try:
      if start and end and cli.to_utc(start,s['local_utc_offset']) > cli.to_utc(end,s['local_utc_offset']):
        raise InputError('Start must not be later than end.')
      expression = short(data.get('query', ''), 8192)
      if expression or start or end:
        try:
          caps = cli.searchable_field_capabilities(s['es'], index)
        except Exception as exc:
          raise InputError('Cannot validate query or timestamp fields. Check field metadata access for this index.') from exc
        if start or end:
          if not set(caps.get(s['timestamp'], {})) & {'date', 'date_nanos'}:
            raise InputError('Choose a mapped date field for the time range: ' + s['timestamp'])
        clause = compile_query(expression, caps)
        if clause is not None:
          s['query_filter']['bool']['filter'] = [clause]
      cli.apply_cli_query_options(s, opts, interactive=False)
      cli.apply_cli_output_options(s, opts)
      exact = data.get('exact_source', False)
      if type(exact) is not bool:
        raise InputError('Invalid exact-source setting.')
      if exact:
        pairs = cli.parse_filter_specs(opts['--filter'])
        if len(pairs) != 1 or any(c in pairs[0][1] for c in '*?'):
          raise InputError('Exact source checking requires one include filter without wildcards.')
        s['output_filter_field'], s['output_filter_value'] = pairs[0]
    except (ValueError, OverflowError) as exc:
      raise InputError(str(exc)) from exc
    if data.get('split'):
      targets = concrete_indices(s['es'], index)
    else:
      targets = [index]
    if not targets:
      raise InputError('No matching index.')
    counts = {n:number_of(s['es'], n, s['query_filter']) for n in targets}
    token = secrets.token_urlsafe(18)
    with self.lock:
      now = monotonic()
      self.previews = {k:v for k,v in self.previews.items() if v[0] > now}
      if len(self.previews) >= 32:
        self.previews.pop(next(iter(self.previews)))
      self.previews[token] = (now+600, s, folder, counts)
    return dict(token=token, counts=counts, total=sum(counts.values()), query=s['query_filter'], warning=s.get('field_warning'), name=name)

  def _job(self, label):
    ident = secrets.token_urlsafe(12)
    if len(self.jobs) >= 40:
      old = self.jobs.pop(next(iter(self.jobs)))
      for item in old['files']:
        self.files.pop(item['id'], None)
    self.jobs[ident] = dict(id=ident, label=label, state='running', progress='', rows=[], files=[])
    return ident

  def remember(self, ident, path, label):
    fid = secrets.token_urlsafe(15)
    self.files[fid] = path
    self.jobs[ident]['files'].append(dict(id=fid, name=path.name, label=label))

  def start(self, token):
    with self.lock:
      preview = self.previews.get(short(token, 80))
      if not preview or preview[0] < monotonic():
        raise InputError('Preview expired or already used. Count matches again.')
      if not self.active.acquire(False):
        raise InputError('Another job is running.')
      _, s, folder, counts = self.previews.pop(token)
      ident = self._job(s['output_name'])
      threading.Thread(target=self._export, args=(ident,s,folder,counts), daemon=True).start()
      return ident

  def _export(self, ident, base, folder, counts):
    job = self.jobs[ident]
    try:
      for index, matched in counts.items():
        row = dict(index=index, matched=matched, exported=0, state='running')
        with self.lock:
          job['rows'].append(row)
          job['progress'] = 'Checking '+index

        # Bind disk checkpoints to the exact query, cluster, projection and output semantics.
        with self.lock:
          active = self.session or {}
        signature = [active.get('url',''), active.get('username',''), index,
                     base['query_filter'], base['export_fields'], base.get('output_filter_field'), base.get('output_filter_value'),
                     base['timestamp'], base['export_utc_offset'], base['TimeSeries'], base['export-csv']]
        fingerprint = hashlib.sha256(json.dumps(signature,sort_keys=True,ensure_ascii=True).encode()).hexdigest()[:20]
        name = base['output_name']
        directory = inside(self.root, 'web', folder, name, fingerprint)
        directory.mkdir(parents=True, exist_ok=True)

        def progress(done, total, line):
          with self.lock:
            row['exported'] = done
            job['progress'] = line
        s = dict(base,index_name=index,fullpath=str(directory),on_progress=progress)
        with output_lock(directory):
          exported, state, artifacts = self._finish(s, directory, matched)
        with self.lock:
          row.update(exported=exported,state=state)
          for artifact in artifacts:
            self.remember(ident,artifact,index)
      with self.lock:
        job['state'] = 'mismatch' if any(r['state']=='mismatch' for r in job['rows']) else 'complete'
    except (Exception, SystemExit) as exc:
      with self.lock:
        job['state'] = 'failed'
        if job['rows'] and job['rows'][-1]['state']=='running':
          job['rows'][-1]['state']='failed'
        job['progress'] = str(exc) if isinstance(exc,InputError) else 'Export failed. Check cluster access and disk space; preview the same job to retry.'
    finally:
      self.active.release()

  def _finish(self, settings, directory, matched):
    name = settings['FileNameOther']
    raw = directory / (name + '.ndjson')
    output = directory / (name + '.csv') if settings['export-csv'] else raw
    check, manifest = directory / (name + '.checksums'), directory / 'all.checksums'
    cached = manifest.is_file()
    if not cached:
      if count(settings['es'], settings['index_name'], settings['query_filter']) != matched:
        raise InputError('Match count changed. Count again before exporting.')
      # Only convert after the exporter has completed and written its NDJSON checksum.
      engine.ExportIndex(settings['es'], dict(settings, **{'export-csv': False}), 'none')
    if not check.is_file():
      raise InputError('Export did not finish. Retry with the same options to resume.')
    try:
      meta = json.loads(check.read_text(encoding='utf-8'))
      if cached and json.loads(manifest.read_text(encoding='utf-8')) != meta:
        raise ValueError('manifest mismatch')
      saved = output if output.name in meta else raw
      record = meta[saved.name]
      exported = record['events']
      if (cached and saved != output or type(exported) is not int or exported < 0
          or not saved.is_file() or (record['sha1'], record['size']) != engine.CalcChecksum(str(saved))):
        raise ValueError('invalid artifact')
    except (KeyError, TypeError, ValueError, OSError) as exc:
      raise InputError('Saved export failed its checksum check. Preserve it and choose a new output name.') from exc
    if (cached and record.get('matched', exported) != matched or exported > matched
        or exported != matched and not settings.get('output_filter_field')):
      return exported, 'mismatch', []
    if not cached:
      if saved != output:
        fields = settings['export_fields']
        if exported:
          engine.convertCSV(str(raw), event_keys=fields if isinstance(fields, list) else None)
        else:
          output.write_text('', encoding='utf-8')
        digest, size = engine.CalcChecksum(str(output))
        record = {'sha1': digest, 'size': size, 'events': exported}
      record['matched'] = matched
      encoded = json.dumps({output.name: record})
      for target in (check, manifest):
        stage = target.with_suffix('.checksums.tmp')
        stage.write_text(encoded, encoding='utf-8')
        stage.replace(target)
      if output != raw and raw.is_file():
        raw.unlink()  # Both checksum files now describe the finished CSV, not its staging file.
    state = 'skipped' if cached else 'source-filtered' if exported != matched else 'verified'
    return exported, state, [output, check, manifest]

  def history(self):
    with self.lock:
      return deepcopy(list(reversed(self.jobs.values())))

  def artifact(self, ident):
    with self.lock:
      path = self.files.get(ident)
    if not path or inside(self.root, *path.relative_to(self.root).parts) != path or not path.is_file() or path.stat().st_nlink != 1:
      raise InputError('File not available.')
    return path

  def filter(self, stream, length, data, existing=None):
    field = short(data.get('field','agent.name'), 255)
    values = FilterExport.patterns([short(data.get('values',''), 4096)])
    if not field:
      raise InputError('Enter a field to filter.')
    source = self.artifact(existing) if existing else None
    suffix = source.suffix if source else Path(short(data.get('file',''),255)).suffix.lower()
    if suffix not in ('.csv','.ndjson','.jsonl','.json'):
      raise InputError('Choose a CSV or newline-delimited JSON file.')
    output_name = filename(data.get('name') or 'filtered')
    if not self.active.acquire(False):
      raise InputError('Another job is running.')
    try:
      parent = inside(self.root,'web','filtered-files')
      parent.mkdir(parents=True,exist_ok=True)
      folder = Path(tempfile.mkdtemp(dir=parent))
      output = folder/(output_name+suffix)
      # Temporary upload never replaces a source or becomes a downloadable artifact.
      with tempfile.TemporaryDirectory(dir=folder) as td:
        if source is None:
          source = Path(td)/('input'+suffix)
          with source.open('xb') as file:
            while length:
              block = stream.read(min(length, 65536))
              if not block:
                raise InputError('Truncated upload.')
              file.write(block)
              length -= len(block)
        try:
          scanned, kept = FilterExport.filter_file(source,output,field,values)
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
          raise InputError('Check file encoding, field name and record format.') from exc
      with self.lock:
        ident = self._job(output_name)
        self.jobs[ident].update(state='complete',progress=f'Scanned {scanned:,} · kept {kept:,}')
        self.remember(ident,output,'Filtered file')
      return ident
    finally:
      self.active.release()
