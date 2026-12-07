"""Run the local Billing Recon dashboard."""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import webbrowser
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from close_period import DEMO_MONTH, OCT
from recon import MAX_BYTES, sample_files
from run_recon import snapshot_from
from source_set import compact

HTML = (Path(__file__).resolve().parent / 'dashboard.html')


class Dashboard(BaseHTTPRequestHandler):
    def send(self, payload, mime='application/json', status=200):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == '/' and self.headers.get('Host') == self.server.host:
            self.send(HTML.read_bytes(), 'text/html; charset=utf-8')
        else:
            self.send_error(404)

    def do_POST(self):
        if (self.headers.get('Host') != self.server.host or
                self.headers.get('Origin') != 'http://' + self.server.host or
                self.headers.get('X-Billing-Recon') != 'run'):
            self.send_error(403)
            return
        try:
            month = DEMO_MONTH
            if self.path == '/sample':
                files = list(sample_files())
            elif self.path == '/upload':
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= MAX_BYTES:
                    raise ValueError('Choose source files totaling less than 80 MB.')
                content_type = self.headers.get('Content-Type','')
                if not content_type.startswith('multipart/form-data;'):
                    raise ValueError('Expected a file upload.')
                message = BytesParser(policy=policy.default).parsebytes(
                    f'Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n'.encode()
                    + self.rfile.read(size))
                files = [(part.get_filename(), part.get_payload(decode=True))
                         for part in message.iter_parts() if part.get_filename()]
                month = self.headers.get('X-Billing-Month', DEMO_MONTH)
                if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',month):
                    raise ValueError('Choose a valid close month.')
                if not files:
                    raise ValueError('No files received.')
            else:
                self.send_error(404)
                return
            if month == OCT:
                payload = json.dumps(compact(snapshot_from(files))).encode()
            else:
                # Isolate the selected period from the running demo and other requests.
                inputs = [[name,base64.b64encode(data).decode()] for name,data in files]
                worker = ('import base64,json,sys; from run_recon import snapshot_from; '
                          'from source_set import compact; '
                          'files=[(name,base64.b64decode(data)) for name,data in json.load(sys.stdin)]; '
                          'json.dump(compact(snapshot_from(files)),sys.stdout)')
                result = subprocess.run([sys.executable,'-B','-c',worker],
                    input=json.dumps(inputs).encode(),capture_output=True,
                    cwd=HTML.parent,env={**os.environ,'BILLING_RECON_MONTH':month})
                if result.returncode:
                    raise ValueError(result.stderr.decode(errors='replace').splitlines()[-1])
                payload = result.stdout
            self.send(payload)
        except Exception as error:
            self.send(json.dumps({'error': str(error)}).encode(), status=422)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--port', type=int, default=0)
    args.add_argument('--no-open', action='store_true')
    options = args.parse_args()
    with HTTPServer(('127.0.0.1', options.port), Dashboard) as server:
        server.host = f'127.0.0.1:{server.server_port}'
        url = 'http://' + server.host
        print(f'Billing Recon upload screen: {url}', flush=True)
        print('Keep this window open while using Billing Recon.', flush=True)
        if not options.no_open:
            if sys.platform == 'darwin':
                opened = subprocess.run(['/usr/bin/open', url], check=False).returncode == 0
            else:
                opened = webbrowser.open(url)
            if not opened:
                print('Open the address above in your browser to upload files.', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
