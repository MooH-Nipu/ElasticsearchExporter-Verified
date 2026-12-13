#!/usr/bin/env python3

from datetime import datetime, timedelta, timezone
from time import monotonic, sleep, strftime
from collections import deque
from elasticsearch import Elasticsearch, NotFoundError
from datetime import datetime
import json, csv, os, sys
import hashlib
import traceback
from copy import deepcopy


def GetListGroups(es, index_name, settings):
  search_q = { "aggs": { settings['field_name'] : { "terms": { "field": settings['field_name'] + ".keyword",
        "order": { "_count": "desc" },
        "size": 500 } } },
        "size": 0, "script_fields": {}, "stored_fields": [ "*" ],
        "_source": { "excludes": [] },
        "query": settings['query_filter'] }

  if 'field_filter' in settings.keys():
    print (search_q['query']['bool']['filter'] )
    search_q['query']['bool']['filter'] = [ { "match_phrase": { settings['field_name'] + ".keyword"  : settings['field_filter'] } } ]
    print (search_q['query']['bool']['filter'] )

  #results = es.search(index=index_name, body=json.dumps(search_q), request_timeout = 60 )  
  results = es.search(index=index_name, query=json.dumps(search_q['query']), size=500, aggs=search_q['aggs'] )  

  if not results['timed_out']:
    if results['aggregations'][settings['field_name']]['sum_other_doc_count'] != 0:
      print ("Got other %s, list is not complete" % field_filter)
    ResultsList = {}
    for item in results['aggregations'][settings['field_name']]['buckets']:
      ResultsList[  item['key'] ] =  item['doc_count']
    return ResultsList 
  else:
    print ("search timed out")
    return []
  return []


def MakeFolders(settings):
  if not os.path.exists(settings['fullpath']):
    print ("making folder : %s" % settings['fullpath'] )
    os.makedirs(settings['fullpath'])


def CountLines(filename):
  with open(filename, encoding='utf-8') as f:
    return sum(1 for _ in f)


def LoadCheckpoint(path):
  if not os.path.exists(path):
    return None
  try:
    with open(path, encoding='utf-8') as f:
      state = json.load(f)
  except (OSError, ValueError):
    print("Unreadable checkpoint %s, starting that group over" % path)
    return None
  if not isinstance(state, dict) or 'lines' not in state or not state.get('ts'):
    return None
  return state


def SaveCheckpoint(path, lines, ts, ids, by_index=None):
  tmp = path + '.tmp'
  with open(tmp, 'w', encoding='utf-8') as f:
    json.dump({'lines': lines, 'ts': ts, 'ids': sorted(ids),
               'by_index': {k: sorted(v) for k, v in (by_index or {}).items()}}, f)
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, path)


def TruncateLines(filename, keep):
  """Drop a partially written trailing page. Returns the number of lines kept."""
  with open(filename, 'r+b') as f:
    if keep <= 0:
      f.truncate(0)
      return 0
    offset = 0
    seen = 0
    for line in f:
      offset += len(line)
      seen += 1
      if seen >= keep:
        break
    f.truncate(offset)
    return seen


def CalcChecksum(filename):
  try:
    BLOCKSIZE = 65536
    hasher = hashlib.sha1()
    with open(filename, 'rb') as afile:
      buf = afile.read(BLOCKSIZE)
      while len(buf) > 0:
        hasher.update(buf)
        buf = afile.read(BLOCKSIZE)
      file_sha1 = hasher.hexdigest()
      filesize = os.path.getsize(filename)
      return file_sha1, filesize
  except:
    print ("Failed to calculate sha1 or filesize")
    sys.exit(1)


def FinishFolder(settings, TotalEventCount):
  files = os.listdir(settings['fullpath'] )
  AllChecksums = {}
  AllCount = 0
  FileAllChecksums = settings['fullpath'] + '/all.checksums'
  if not os.path.exists ( FileAllChecksums ):
    for FileName in files:
      if FileName.endswith(".checksums"):
        FullFileName = settings['fullpath'] + '/' + FileName
        with open (FullFileName, 'r', encoding='utf-8') as f:
          contents = json.loads( f.read() )
          for item in contents.keys():
            AllCount += contents[item]['events']
            AllChecksums[item] = contents[item]
    print ("Total items : %s" % AllCount)
    if AllCount == TotalEventCount:
      print ("Exported every item in the index")
      print (AllChecksums)
      with open(FileAllChecksums, 'w', encoding='utf-8') as f:
        f.write( json.dumps( AllChecksums ))
    elif not settings['NoGroup']:
      print ("Exported filtered search")
      print ("AllCount                : %s" % AllCount)
    else:
      print (settings)
      print ("AllCount != TotalEventCount")
      print ("AllCount                : %s" % AllCount)
      print ("TotalEventCount (index) : %s" % TotalEventCount)
  else:
    print ("found all.checksums, nothing to do")


def _rate(samples, done, elapsed):
  """docs/second over the sample window, so slow pages stop poisoning the ETA."""
  if samples and len(samples) >= 2:
    (t0, n0), (t1, n1) = samples[0], samples[-1]
    return (n1 - n0) / (t1 - t0) if t1 > t0 else 0
  return done / elapsed if done and elapsed else 0


def progress_line(done, total, elapsed=0.0, width=30, samples=None):
  ratio = min(done / total, 1) if total else 1
  filled = int(width * ratio)
  rate = _rate(samples, done, elapsed)
  eta = 0 if not rate or ratio >= 1 else (total - done) / rate
  minutes, seconds = divmod(max(0, int(eta)), 60)
  hours, minutes = divmod(minutes, 60)
  eta_text = '%02d:%02d:%02d' % (hours, minutes, seconds) if hours else '%02d:%02d' % (minutes, seconds)
  if samples is not None and len(samples) < 3:   # not enough data yet, do not guess
    eta_text = '--:--'
  suffix = ''
  if samples is not None and len(samples) >= 3 and rate:
    suffix = ' | %s/s' % (f'{rate:,.0f}' if rate >= 10 else f'{rate:.1f}')
  return "Progress: [%s%s] %.1f%% | %s/%s | ETA %s%s" % (
    '#' * filled, '-' * (width - filled), ratio * 100, f'{done:,}', f'{total:,}', eta_text, suffix)


def write_progress(line, final=False, stream=None):
  stream = stream or sys.stdout
  stream.write('\r\x1b[2K' + line + ('\n' if final else ''))
  stream.flush()


def SearchGroup(es, index_name, settings, field_filter, TotalExported = 0, ExcludeField = False, AllItems = False ):
  print ("Exporting : %s for index %s" % ( field_filter, index_name ) )
 
  if AllItems:
    ForcePIT = True
  else: 
    ForcePIT = False

  if settings['TimeSeries'] == False: #no @timestamp
    search_q = {
      "size" : settings['page_size'],
      "query" : settings['query_filter'] }

  else:
    search_q = {
      "size" : settings['page_size'],
      "query" : settings['query_filter'],
      "sort": [{ settings['timestamp'] : { "order": "asc", "format": "strict_date_optional_time_nanos" } }  ] }

  #apply field filter
  if 'field_filter' in settings.keys():
    search_q['query']['bool']['filter'] = [ { "match_phrase": { settings['field_name'] + ".keyword"  : settings['field_filter'] } } ]

  if ExcludeField:
    #All items with no group 
    search_q["query"]["bool"]["must_not"] =  [ { "exists": { "field": settings['field_name'] + ".keyword" } } ] 
  elif not AllItems:
    #select 1 group
    search_q["query"]["bool"]["filter"].append( { "match_phrase": { settings['field_name'] + ".keyword" : field_filter } }  )

  if settings['TimeSeries'] == False:
    print ("Removing time")
    search_q['sort'] = {"_shard_doc": "desc"}
    ForcePIT = True

  export_file = settings['fullpath'] + '/' + field_filter + '.ndjson'
  checkpoint_file = export_file + '.checkpoint'
  resume = None
  if settings.get('resume', True) and settings['TimeSeries'] != False:
    resume = LoadCheckpoint(checkpoint_file)
  if resume and not os.path.isfile(export_file):
    resume = None
  if resume:
    kept = TruncateLines(export_file, resume['lines'])
    if kept < resume['lines']:
      print ("Checkpoint says %s lines but %s only has %s, restarting that group"
             % (f'{resume["lines"]:,}', export_file, f'{kept:,}'))
      os.remove(checkpoint_file)
      resume = None
    else:
      print ("Resuming %s at %s lines (%s)" % (field_filter, f'{kept:,}', resume['ts']))
  if not resume:
    for stale in (export_file, checkpoint_file):
      if os.path.exists(stale):
        os.remove(stale)   # no checkpoint, previous bytes are unusable

  PITKeepAlive = settings.get('pit_keepalive', '5m')
  pit = {'id': es.open_point_in_time(index=index_name, keep_alive=PITKeepAlive)['id'], 'keep_alive': PITKeepAlive}
  search_q['pit'] = pit
  try:
    if settings['TimeSeries'] != False:
      sort_clause = [ { settings['timestamp'] : { "order": "asc", "format": "strict_date_optional_time_nanos" } }, { "_shard_doc" : "asc" } ]
    else:
      sort_clause = [ { "_shard_doc" : "desc" } ]
    source_kwargs = source_search_kwargs(settings)
    multi = any(c in index_name for c in '*?,') or index_name == '_all'
    anchor = resume.get('ts') if resume else None
    ids = set(resume.get('ids', [])) if resume else set()
    by_index = {k:set(v) for k,v in resume.get('by_index', {}).items()} if resume else {}
    if resume:
      # re-enter at the last completed timestamp, then drop the anchor docs already on disk.
      # a fresh PIT means the old search_after cursor is worthless, so this is the only safe join.
      search_q['query'] = json.loads(json.dumps(search_q['query']))
      filters = search_q['query']['bool'].setdefault('filter', [])
      filters.append({ "range" : { settings['timestamp'] : { "gte" : resume['ts'] } } })
      if multi and by_index:
        for idx, written in by_index.items():
          filters.append({'bool': {'must_not': [{'bool': {'filter': [
            {'term': {'_index': idx}}, {'ids': {'values': sorted(written)}}]}}]}})
      elif resume.get('ids'):
        filters.append({ "bool" : { "must_not" : [ { "ids" : { "values" : resume['ids'] } } ] } })
    results = es.search(query=search_q['query'], pit=dict(search_q['pit']), size=settings['page_size'], sort=sort_clause, request_timeout=settings['request_timeout'], rest_total_hits_as_int=True, track_total_hits=True, **source_kwargs)
    expected = results['hits']['total']
    if isinstance(expected, dict):
      if expected.get('relation') == 'gte':
        raise ValueError('Expected an exact PIT count')
      expected = expected['value']

    already = resume['lines'] if resume else 0
    total = already + expected
    print ("Total items to export : %s" % ( f'{total:,}' ) )
    pit['id'] = results.get('pit_id', pit['id'])
    if results.get('timed_out') or results.get('_shards', {}).get('failed'):
      return {'failed': True, 'message': 'Search timed out or a shard failed'}
    if expected == 0:
      if not resume:
        open(export_file, 'a', encoding='utf-8').close()
      elif os.path.exists(checkpoint_file):
        os.remove(checkpoint_file)
      return {'failed': False, 'message': 'completed'}

    CurrentExported = 0
    on_disk = already          # lines actually written; may trail CurrentExported
    search_after = False
    first_page = results
    started = monotonic()
    samples = deque([(0.0, 0)], maxlen=10)
    msg_WriteResults = { "failed" : False, "message" : "completed" }
    while True:
      if first_page is not None:
        results = first_page
        first_page = None
      else:
        results = es.search(query=search_q['query'], pit=dict(pit), size=settings['page_size'], sort=sort_clause, request_timeout=settings['request_timeout'], search_after=search_after, **source_kwargs)
        pit['id'] = results.get('pit_id', pit['id'])
        if results.get('timed_out') or results.get('_shards', {}).get('failed'):
          return {'failed': True, 'message': 'Search timed out or a shard failed'}

      hits = results['hits']['hits']
      if not hits:
        break      # guard against a server that returns an empty tail page
      CurrentExported += len (hits)
      elapsed = monotonic() - started
      samples.append((elapsed, CurrentExported))
      if not settings.get('on_progress'):
        write_progress(progress_line(already + CurrentExported, total, elapsed, samples=samples))

      msg_WriteResults = WriteResults(settings, field_filter, expected, results, IgnoreCount = True, ExcludeField = ExcludeField )
      if msg_WriteResults['failed']:
        return msg_WriteResults

      if msg_WriteResults.get('sort'):
        search_after = msg_WriteResults['sort']

      #checkpoint only after the page is on disk
      on_disk += msg_WriteResults.get('written', 0)
      if settings['TimeSeries'] and settings.get('resume', True) and msg_WriteResults.get('ts'):
        current = msg_WriteResults['ts']
        if current != anchor:
          anchor, ids, by_index = current, set(), {}
        ids.update(msg_WriteResults['ids'])
        if multi:
          for hit in hits:
            if hit['sort'][0] == anchor:
              by_index.setdefault(hit['_index'], set()).add(hit['_id'])
        SaveCheckpoint(checkpoint_file, on_disk, anchor, ids, by_index)

      if settings.get('on_progress'):
        settings['on_progress'](on_disk, total, progress_line(on_disk, total, elapsed, samples=samples))
      #break if got all results
      if CurrentExported >= expected:
        break
      if settings.get('check_pause') and msg_WriteResults.get('ts'):
        settings['check_pause'](settings['page_delay'])
      elif settings['page_delay']:
        sleep(settings['page_delay'])

    if CurrentExported != expected:
      return {'failed': True, 'message': 'Search ended before every match was read'}
    if not settings.get('on_progress'):
      write_progress(progress_line(on_disk, total, monotonic() - started, samples=samples), final=True)
    if os.path.exists(checkpoint_file):
      os.remove(checkpoint_file)
    return msg_WriteResults
  finally:
    try:
      es.close_point_in_time(body={'id': pit['id']})
    except Exception:
      print('Could not close PIT; it will expire after its keep-alive.')


def filter_hits(hits, field, expected):
  path = field.removesuffix('.keyword').split('.')

  def value(hit):
    current = hit.get('_source', {})
    for part in path:
      if not isinstance(current, dict) or part not in current:
        return None
      current = current[part]
    return current

  return [hit for hit in hits if value(hit) == expected]


def convert_timestamps(item, timestamp='@timestamp', utc_offset=7):
  item = json.loads(json.dumps(item))

  def convert(value):
    if isinstance(value, dict):
      for key, child in value.items():
        if key == timestamp and isinstance(child, str):
          parsed = datetime.fromisoformat(child.replace('Z', '+00:00'))
          value[key] = parsed.astimezone(timezone(timedelta(hours=utc_offset))).isoformat(timespec='milliseconds')
        else:
          convert(child)
    elif isinstance(value, list):
      for child in value:
        convert(child)

  convert(item)
  return item


def source_search_kwargs(settings):
  fields = settings.get('export_fields')
  if isinstance(fields, list):
    guard = settings.get('output_filter_field')
    return {'source_includes': list(dict.fromkeys([*fields, guard.removesuffix('.keyword')])) if guard else fields}
  return {}


def _source_value(source, field):
  if not isinstance(source, dict):
    return None, False
  if field in source:
    return source[field], True
  current = source
  for part in field.split('.'):
    if not isinstance(current, dict) or part not in current:
      return None, False
    current = current[part]
  return current, True


def _set_source_value(target, field, value):
  parts = field.split('.')
  current = target
  for part in parts[:-1]:
    child = current.get(part)
    if not isinstance(child, dict):
      child = {}
      current[part] = child
    current = child
  current[parts[-1]] = deepcopy(value)


def project_source(source, fields):
  if fields == 'all':
    return deepcopy(source) if isinstance(source, dict) else {}
  projected = {}
  if not isinstance(source, dict):
    return projected
  for field in fields or []:
    value, found = _source_value(source, field)
    if found:
      _set_source_value(projected, field, value)
  return projected


def export_item(item, export_fields, timestamp='@timestamp', utc_offset=7):
  if export_fields is None:
    return convert_timestamps(item, timestamp, utc_offset)
  source = project_source(item.get('_source', {}), export_fields)
  return convert_timestamps(source, timestamp, utc_offset)


def WriteResults(settings, field_filter, expected, results, IgnoreCount = False, ExcludeField = False):
  if not results['timed_out']:
    if results['_shards']['failed'] == 0:
      total = results['hits']['total']
      total = total['value'] if isinstance(total, dict) else total
      if total == expected or IgnoreCount or ExcludeField:
        page = results['hits']['hits']
        # resume anchor: highest timestamp in this page plus every _id sharing it,
        # so a restart can continue with range + ids must_not instead of a dead PIT sort
        anchor_ts = None
        anchor_ids = []
        if page and isinstance(page[-1].get('sort'), list):
          anchor_ts = page[-1]['sort'][0]
          anchor_ids = [hit['_id'] for hit in page
                        if isinstance(hit.get('sort'), list) and hit['sort'][0] == anchor_ts]

        ExportFile = open ( settings['fullpath'] + '/' + field_filter + '.ndjson', 'a', encoding='utf-8')
        hits = page
        if settings.get('output_filter_field'):
          hits = filter_hits(hits, settings['output_filter_field'], settings['output_filter_value'])
        for item in hits:
          item = export_item(
            item,
            settings.get('export_fields'),
            settings.get('timestamp', '@timestamp'),
            settings.get('export_utc_offset', 7),
          )
          ExportFile.write(json.dumps(item, ensure_ascii=False, separators=(',', ':')))
          ExportFile.write('\n')
        ExportFile.close()

        Message = { "failed" : False, "message" : "completed", "written" : len(hits),
                    "ts" : anchor_ts, "ids" : anchor_ids }
        #Get sort value for last item
        if page and isinstance(page[-1].get('sort'), list):
          Message['sort'] = page[-1]['sort']

        return Message 
      else:
        print ("Got a different count of results")
        print (total)
        print (expected)
        return { "failed" : True, "message" : "Got a different number of results" }        
    else:
      print ("some shards failed")
      return { "failed" : True, "message" : "some shards failed" }
  else:
    print ("search timed out")
    return { "failed" : True, "message" : "search timed out" }
  return { "failed" : True, "message" : "unknown" }


def ProcessGroup(es, index_name, settings, group, ExcludeField = False, AllItems = False ):
  #search and write results to disk
  message = SearchGroup(es, index_name, settings, group, ExcludeField = ExcludeField, AllItems = AllItems )

  source = settings['fullpath'] + '/' + group + '.ndjson'

  if message['failed']:
    print (message)
    # keep the partial ndjson + checkpoint so the next run continues instead of restarting
    if os.path.exists(source) and os.path.getsize(source):
      print ("Keeping partial file %s, rerun to resume" % source)
    if message['message'] == "search returned 0 results" and os.path.exists(source):
      os.remove(source)
  else:
    #This can happen when there are no items when exclude field
    if message['message'] == "search returned 0 results":
      return

    #write checksum file 
    file_sha1, filesize = CalcChecksum(source)  
    file_lc = CountLines(source)
    checksums = { group + ".ndjson" : { "sha1" : file_sha1, "size" : filesize, "events" : file_lc }}
    print ("Exported file stats : %s" % checksums)
    with open (settings['fullpath'] + '/' + group + '.checksums', 'w', encoding='utf-8') as f:
      f.write(json.dumps(checksums))
      f.close()


def ExportIndex(es, settings, TimeSeries, ExcludeField = False, AllItems = True, Debug = False):

  if 'NoGroup' in settings.keys():
    if settings['NoGroup'] != False:
      print ("No time field - based on NoGroup in settings")
      ExcludeField = False #All in one export
      AllItems = True

  if not IndexExists(es, settings['index_name']):
    print ("Index does not exist : %s" % settings['index_name'] )

  #Create a check to see if all documents in this index have been exported
  if settings['debug']:
    print ("ExportIndex : %s" % settings)
  MakeFolders(settings)

  #Get a list of groups + group not exists
  if not AllItems:
    GroupList = GetListGroups(es, settings['index_name'], settings)

    if settings['debug']:
      print (len(GroupList))
    for group in GroupList.keys():
      if settings['debug']:
        print ( "%s : %s" % (group, f'{GroupList[group]:,}' ) )

      #delete uncompressed .ndjson file (possible error from last run)
      file_ndjson = settings['fullpath'] + '/' + group + '.ndjson'
      file_sha = settings['fullpath'] + '/' + group + '.checksums'

      if not os.path.exists( file_sha ):
        if os.path.exists( file_ndjson ) and not os.path.exists( file_ndjson + '.checkpoint' ):
          os.remove( file_ndjson )
        ProcessGroup(es, settings['index_name'], settings, group )
        if settings['export-csv'] and os.path.isfile(file_sha):
          convertCSV(
            file_ndjson,
            remove_source=True,
            event_keys=settings.get('export_fields') if isinstance(settings.get('export_fields'), list) else None,
          )

  #again for results with no group
  group = settings['FileNameOther']
  file_ndjson = settings['fullpath'] + '/' + group + '.ndjson'
  file_sha = settings['fullpath'] + '/' + group + '.checksums'
  if not os.path.exists( file_sha ):
    if os.path.exists( file_ndjson ) and not os.path.exists( file_ndjson + '.checkpoint' ):
      print ("Removing file %s and re-exporting results" % file_ndjson) 
      os.remove( file_ndjson )
    ProcessGroup(es, settings['index_name'], settings, group, ExcludeField = ExcludeField, AllItems = AllItems )
    if settings['export-csv'] and os.path.isfile(file_sha):
      convertCSV(
        file_ndjson,
        remove_source=True,
        event_keys=settings.get('export_fields') if isinstance(settings.get('export_fields'), list) else None,
      )
  
def CountExported(settings):
  total = 0
  if not os.path.exists(settings['fullpath']):
    return total
  for filename in os.listdir(settings['fullpath']):
    if filename.endswith('.checksums') and filename != 'all.checksums':
      with open(os.path.join(settings['fullpath'], filename), 'r', encoding='utf-8') as f:
        total += sum(item['events'] for item in json.load(f).values())
  return total


#export events for an index
def IndexExists(es, index_name):
  # HEAD /<index> comes back as a body-less 400 on some clusters/proxies, which the client
  # surfaces as BadRequestError(400, 'None') with no reason in it. A cat.indices GET answers
  # the same question and carries a readable error body when the server does reject it.
  try:
    return bool(es.cat.indices(index=index_name, format='json', h='index', expand_wildcards='open'))
  except NotFoundError:
    return False


def ProcessIndex(settings, AllItems = True):
    es = settings['es']

    settings['output_name'] = settings.get('output_name') or settings['index_name'].replace('*', 'all')
    index_folder = settings['index_name'].replace('*', 'all')
    settings['fullpath'] = settings['backup_folder'] + '/' + index_folder + '/' + settings['output_name']
    settings['all_checksum']   = settings['fullpath'] + '/all.checksums'

    # Tests to see if script should be called
    # 1. check if the index exists
    # 2. check for all.checksums in the folder
    if IndexExists(es, settings['index_name']):
      if not os.path.exists(settings['all_checksum']):
        countItems = es.count(index=settings['index_name'], query=settings['query_filter'])
        matched = countItems['count']
        print ("Query matched %s documents" % f'{matched:,}')
        if input("Continue export? [y/N]: ").strip().lower() not in ('y', 'yes'):
          print ("Export cancelled")
          return
        try:
          ExportIndex(es, settings, 'none', AllItems = AllItems)
          #writes 'all.checksums' file
          #If the script is run again, it won't re-export a 2nd time
          FinishFolder(settings, matched)
          exported = CountExported(settings)
          if exported == matched:
            print ("VERIFIED: exported %s of %s matched documents" % (f'{exported:,}', f'{matched:,}'))
          else:
            print ("MISMATCH: exported %s of %s matched documents" % (f'{exported:,}', f'{matched:,}'))
        except Exception:
          print ("Export failed in ProcessIndex")
          traceback.print_exc()
      else:
        print ("found an all.checksums file, skipping folder %s" % settings['fullpath'] )
    else:
      print ("Index does not exist : %s" % settings['index_name'] )

#convertCSV functions for reading ndjson and writing csv
#nested objects are converted to dotted notation
# { "ip" : { "address" : "" }} 
# to { "ip.address" : "" }
def convertCSV_FlattenDict(item, baseName):
  NewItem = {}
  for item2 in item.keys():
    if baseName != '': 
      ItemKey = baseName + "." + item2
    else:
      ItemKey = item2
    if isinstance(item[item2], dict):
      NewItem.update( convertCSV_FlattenDict(item[item2], ItemKey) )
    else:
      NewItem[ItemKey] = json.dumps(item[item2], ensure_ascii=False) if isinstance(item[item2], (list, dict)) else item[item2]
  return NewItem

def convertCSV_FlattenItem(item):
  NewItem = {}
  for item2 in item.keys():
    if isinstance(item[item2], dict):
      if item2 == '_source':
        NewItem.update ( convertCSV_FlattenDict(item[item2], '') )
      else:
        NewItem.update ( convertCSV_FlattenDict(item[item2], item2) )
    else:
      NewItem[item2] = json.dumps(item[item2], ensure_ascii=False) if isinstance(item[item2], (list, dict)) else item[item2]
  return NewItem

def convertCSV_WriteCSVFile(FileJSON, FileCSV, EventKeys):
  with open(FileCSV, 'w', newline='', encoding='utf-8')  as output_file:
    dict_writer = csv.DictWriter(output_file, fieldnames=EventKeys, restval='', extrasaction='ignore')
    dict_writer.writeheader()

    #read the JSON file again and write csv file
    with open(FileJSON, 'r', encoding='utf-8') as f:
      for line in f:
        lineJSON = convertCSV_FlattenItem ( json.loads(line) )
        dict_writer.writerow(lineJSON)

#reads JSON file and finds all field names
#used for the first line of the csv file
def convertCSV_ReadJSONFile(FileName):
  EventKeys = set()
  with open(FileName, 'r', encoding='utf-8') as f:
    for line in f:
      EventKeys.update(convertCSV_FlattenItem(json.loads(line)))
  return sorted(EventKeys)

def convertCSV(FileJSON, remove_source = False, event_keys = None):
  FileCSV = os.path.splitext(FileJSON)[0] + '.csv'
  print ("converting file %s to csv" % FileJSON)
  EventKeys = event_keys if event_keys is not None else convertCSV_ReadJSONFile(FileJSON)
  convertCSV_WriteCSVFile(FileJSON, FileCSV, EventKeys)
  if remove_source:
    os.remove(FileJSON)
  return FileCSV

def ProcessMultipleIndexes(settings):
  res = settings['es'].indices.get(index=settings['index_name'])
  #print list of indexes to be exported
  print ("Selected %s indices to export" % len(res.keys()))
  for index_name in res.keys():
    countItems = settings['es'].count( index = index_name )
    print ("Found index %s which contains %s documents" % ( index_name, f'{countItems["count"]:,}' ))

  for index_name in res.keys():
    settings['index_name'] = index_name
    ProcessIndex(settings)

if __name__ == "__main__":
  print ("This is the ElasticExporter library - please use ElasticExporterCLI.py instead")
