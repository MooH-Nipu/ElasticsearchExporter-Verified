"""Single-user ElasticExporter browser interface. Run: python ElasticExporterWeb.py"""
import argparse
import json
import secrets
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

from elasticsearch import NotFoundError

import ElasticExporterCLI as cli
from ElasticExporterSettings import LoadSettings
from WebExports import InputError, Jobs, index_name

ASSETS = Path(__file__).with_name('web')
STATIC = {'/':('index.html','text/html; charset=utf-8'), '/app.js':('app.js','text/javascript; charset=utf-8'), '/app.css':('app.css','text/css; charset=utf-8')}


class LocalServer(ThreadingHTTPServer):
  def __init__(self, port, settings):
    self.jobs = Jobs(settings)
    self.nonce = secrets.token_urlsafe(32)
    # ponytail: one trusted local operator. A shared service needs auth and isolated job ownership.
    super().__init__(('127.0.0.1',port), Handler)


class Handler(BaseHTTPRequestHandler):
  server: LocalServer

  def setup(self):
    super().setup()
    self.connection.settimeout(120)

  def log_message(self, format, *args):
    pass  # Paths and query strings can contain investigation details.

  def headers_for(self, status, length, mime, attachment=None):
    self.send_response(status)
    for k,v in {'Content-Type':mime,'Content-Length':str(length),'Cache-Control':'no-store',
                'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
                'Cross-Origin-Resource-Policy':'same-origin','X-Frame-Options':'DENY',
                'Content-Security-Policy':"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"}.items():
      self.send_header(k,v)
    if attachment:
      self.send_header('Content-Disposition', "attachment; filename*=UTF-8''"+quote(attachment,safe=''))
    self.end_headers()

  def reply(self, status, data, mime='application/json; charset=utf-8'):
    body = data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=True).encode()
    self.headers_for(status,len(body),mime)
    self.wfile.write(body)

  def allowed(self, write=False):
    port = self.server.server_port
    hosts = self.headers.get_all('Host', [])
    if hosts not in ([f'localhost:{port}'], [f'127.0.0.1:{port}']):
      return False
    if self.headers.get('Sec-Fetch-Site') == 'cross-site':
      return False
    if not write:
      return True
    return (self.headers.get_all('Origin',[]) == ['http://'+hosts[0]] and
            self.headers.get_all('X-Export-Token',[]) == [self.server.nonce])

  def do_GET(self):
    if not self.allowed():
      return self.reply(403,{'error':'Local requests only.'})
    try:
      url = urlsplit(self.path)
      jobs = self.server.jobs
      if self.path in STATIC:
        name,mime = STATIC[self.path]
        return self.reply(200,(ASSETS/name).read_bytes(),mime)
      if self.path == '/api/config':
        result = {'defaults':jobs.defaults(),'token':self.server.nonce}
      elif self.path == '/api/indices':
        rows = jobs.es().cat.indices(format='json', h='index', expand_wildcards='open')
        names = sorted({r['index'] for r in rows})
        result = list(dict.fromkeys(cli.index_choices(names)+names))
      elif url.path == '/api/fields':
        params = dict(parse_qsl(url.query,max_num_fields=1,strict_parsing=True))
        caps = cli.searchable_field_capabilities(jobs.es(),index_name(params.get('index')))
        result = [{'name':name,'type':', '.join(sorted(caps[name]))} for name in sorted(caps)]
      elif self.path == '/api/jobs':
        result = jobs.history()
      elif url.path.startswith('/files/') and not url.query:
        path = jobs.artifact(url.path[7:])
        with path.open('rb') as f:
          self.headers_for(200,path.stat().st_size,'application/octet-stream',path.name)
          shutil.copyfileobj(f,self.wfile,65536)
        return
      else:
        return self.reply(404,{'error':'Not found.'})
      self.reply(200,result)
    except (BrokenPipeError,ConnectionResetError):
      return
    except InputError as exc:
      self.reply(400,{'error':str(exc)})
    except NotFoundError:
      self.reply(404,{'error':'No index matches that name. Check the spelling or your read access.'})
    except Exception:
      self.reply(502,{'error':'Cannot read index metadata. Check Elasticsearch access. Manual fields and file filtering are still available.'})

  def do_POST(self):
    if not self.allowed(write=True):
      return self.reply(403,{'error':'Open the local app and refresh the page.'})
    try:
      url = urlsplit(self.path)
      paths = ('/api/preview','/api/start','/api/filter')
      if url.path not in paths:
        return self.reply(404,{'error':'Not found.'})
      sizes = self.headers.get_all('Content-Length',[])
      if self.headers.get('Transfer-Encoding') or len(sizes)!=1 or not sizes[0].isascii() or not sizes[0].isdigit():
        return self.reply(411,{'error':'A fixed content length is required.'})
      length = int(sizes[0]); upload = url.path == '/api/filter' and self.headers.get_content_type() == 'application/octet-stream'
      if length > (512*1024*1024 if upload else 64*1024):
        return self.reply(413,{'error':'File exceeds 512 MiB, or form exceeds 64 KiB. Use the CLI for larger local files.'})
      jobs = self.server.jobs
      if upload:
        data = dict(parse_qsl(url.query,keep_blank_values=True,max_num_fields=4,strict_parsing=True))
        result = {'id':jobs.filter(self.rfile,length,data)}
      else:
        if self.headers.get_content_type()!='application/json' or url.query:
          return self.reply(415,{'error':'Expected a JSON form.'})
        try:
          data = json.loads(self.rfile.read(length))
        except (ValueError,UnicodeError) as exc:
          raise InputError('Invalid JSON form.') from exc
        if not isinstance(data,dict):
          raise InputError('Expected a form object.')
        if url.path=='/api/preview':
          result = jobs.preview(data)
        elif url.path=='/api/start':
          result = {'id':jobs.start(data.get('token'))}
        else:
          if not isinstance(data.get('source'),str) or not data['source']:
            raise InputError('Choose a previous result or upload a file.')
          result = {'id':jobs.filter(None,0,data,data['source'])}
      self.reply(200,result)
    except (BrokenPipeError,ConnectionResetError):
      return
    except InputError as exc:
      self.reply(400,{'error':str(exc)})
    except (ValueError,TypeError):
      self.reply(400,{'error':'Invalid field, file, or value.'})
    except Exception:
      self.reply(502,{'error':'Request failed. Check Elasticsearch access or available disk space.'})


if __name__ == '__main__':
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--port',type=int,default=8765)
  args = parser.parse_args()
  with LocalServer(args.port,LoadSettings(connect=False)) as server:
    print(f'Open http://127.0.0.1:{server.server_port}/ · Ctrl+C to stop',flush=True)
    try:
      server.serve_forever()
    except KeyboardInterrupt:
      pass
