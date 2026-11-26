"""Experimental single-phone OpenStage ringtone provisioning test server."""
import argparse
import datetime as dt
import http.server
import ipaddress
import pathlib
import secrets
import shutil
import socket
import ssl
import tempfile
import threading
import urllib.parse
import urllib.request
import wave
import xml.etree.ElementTree as ET

NS = 'http://www.siemens.com/DLS'
XSI = 'http://www.w3.org/2001/XMLSchema-instance'
ET.register_namespace('', NS)
ET.register_namespace('xsi', XSI)

def tag(s): return '{' + NS + '}' + s

def response(nonce, action, items=None):
    root = ET.Element(tag('DLSMessage'), {'{' + XSI + '}schemaLocation': NS})
    msg = ET.SubElement(root, tag('Message'), {'nonce': nonce})
    ET.SubElement(msg, tag('Action')).text = action
    if items:
        il = ET.SubElement(msg, tag('ItemList'))
        for k, v in items.items():
            ET.SubElement(il, tag('Item'), {'name': k}).text = str(v)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)

def parse(data):
    # No DTD/entities accepted, and caller limits message size.
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise ValueError('DTD not accepted')
    root = ET.fromstring(data)
    if root.tag != tag('WorkpointMessage'):
        raise ValueError('Not a WorkpointMessage')
    msg = root.find(tag('Message'))
    if msg is None or not msg.get('nonce') or len(msg.get('nonce')) > 128:
        raise ValueError('Missing/invalid nonce')
    reason = msg.find(tag('ReasonForContact'))
    if reason is None:
        raise ValueError('Missing ReasonForContact')
    items = msg.findall(tag('ItemList') + '/' + tag('Item'))
    return msg.get('nonce'), (reason.text or '').strip(), reason.attrib, items

class Session:
    def __init__(self, args, password):
        self.args = args
        self.password = password
        self.armed = False
        self.sent = False
        self.lock = threading.Lock()

    def arm(self):
        with self.lock:
            if self.args.deploy and not self.sent:
                self.armed = True

    def handle(self, data):
        nonce, reason, attrs, items = parse(data)
        print(f'RX reason={reason!r}, status={attrs.get("status", "")!r}', flush=True)
        for item in items:
            name = item.get('name', '')
            if name in {'device-type','software-type','software-version','related-device-type'} or name.startswith('file-deployment-'):
                print(f'  {name}: {(item.text or "")[:300]!r} (status={item.get("status", "")!r})', flush=True)
        with self.lock:
            if self.args.deploy and self.armed and not self.sent and reason == 'solicited':
                payload = response(nonce, 'FileDeployment', {
                    'file-server': self.args.bind,
                    'file-pwd': self.password,
                    'file-path': '/',
                    'file-name': 'custom.wav',
                    'file-type': 'RINGTONE',
                    'file-username': 'ringtest',
                    'file-port': self.args.ftp_port,
                })
                self.sent = True
                self.armed = False
                print('TX FileDeployment (custom.wav), waiting for phone status.', flush=True)
                return payload
        print('TX CleanUp (no setting changes)', flush=True)
        return response(nonce, 'CleanUp')

class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    def get_request(self):
        s, addr = self.socket.accept()
        if addr[0] != self.session.args.phone:
            s.close()
            raise OSError('Not selected phone')
        s.settimeout(10)
        try:
            s = self.context.wrap_socket(s, server_side=True)
            return s, addr
        except (OSError, ssl.SSLError) as e:
            print(f'TLS error: {e}', flush=True)
            s.close()
            raise OSError('TLS failed') from e

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Avoid storing request paths or XML credentials.
    def do_POST(self):
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if not 0 < n <= 2 * 1024 * 1024:
                raise ValueError('Invalid message size')
            body = self.rfile.read(n)
            if len(body) != n:
                raise ValueError('Incomplete body')
            reply = self.server.session.handle(body)
        except (ValueError, ET.ParseError, OSError) as e:
            print(f'Invalid request: {e}', flush=True)
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml; charset=utf-8')
        self.send_header('Content-Length', str(len(reply)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(reply)

def create_certificate(folder, ip):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ip)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-dt.timedelta(days=1)).not_valid_after(now+dt.timedelta(days=7))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256()))
    cp, kp = folder/'cert.pem', folder/'key.pem'
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cp, kp

def ftp_server(args, folder, password):
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer
    auth = DummyAuthorizer()
    auth.add_user('ringtest', password, str(folder), perm='elr')
    class RingFTP(FTPHandler):
        def on_connect(self):
            if self.remote_ip != args.phone:
                self.close()
    RingFTP.authorizer = auth
    RingFTP.passive_ports = range(30000, 30010)
    # Default pyftpdlib protections against FTP bounce remain enabled.
    server = FTPServer((args.bind, args.ftp_port), RingFTP)
    server.max_cons = 6
    return server

def contact(args):
    # Only notify the explicitly configured endpoint; never override its DLS address.
    url = f'http://{args.phone}:8085/contact_dls.html/ContactDLS'
    req = urllib.request.Request(url, data=urllib.parse.urlencode({'ContactMe':'true'}).encode(),
                                 headers={'Content-Type':'application/x-www-form-urlencoded'})
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw): return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=8) as r:
            print('ContactMe HTTP:', r.status, repr(r.read(500)))
    except OSError as e:
        print('ContactMe failed:', e)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bind', required=True, help='Local IPv4 address of the provisioning server')
    p.add_argument('--phone', required=True, help='Actual IPv4 address of your single test phone')
    p.add_argument('--port', type=int, default=18443)
    p.add_argument('--ftp-port', type=int, default=21)
    p.add_argument('--wav', type=pathlib.Path, default=pathlib.Path('custom.wav'))
    p.add_argument('--deploy', action='store_true', help='Enable one explicitly armed ringtone deployment')
    p.add_argument('--cert', type=pathlib.Path, help='Existing authorized TLS certificate (PEM)')
    p.add_argument('--key', type=pathlib.Path, help='Private key for --cert (PEM)')
    a = p.parse_args()
    for field in ('bind','phone'):
        ip = ipaddress.IPv4Address(getattr(a, field))
        if not ip.is_private or ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local:
            p.error('Use actual private LAN IPv4 addresses, not wildcard/loopback.')
        setattr(a, field, str(ip))
    if a.bind == a.phone: p.error('PC and phone must have different IP addresses')
    if not (1 <= a.port <= 65535 and 1 <= a.ftp_port <= 65535) or a.port == a.ftp_port:
        p.error('Invalid or overlapping ports')
    if bool(a.cert) != bool(a.key): p.error('--cert and --key must be used together')
    if a.deploy:
        try:
            with wave.open(str(a.wav), 'rb') as w:
                if (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getcomptype()) != (1,2,16000,'NONE'):
                    p.error('Expected uncompressed PCM WAV, mono, 16 bit, 16000 Hz')
                print(f'WAV: {w.getnframes()/w.getframerate():.2f} seconds, {a.wav.stat().st_size} bytes')
        except (OSError, EOFError, wave.Error) as e: p.error(str(e))
    with tempfile.TemporaryDirectory(prefix='ringtest-') as tmp:
        folder = pathlib.Path(tmp)
        # Certificates and private keys are never in the FTP directory.
        media = folder/'media'; media.mkdir()
        cp,kp = (a.cert,a.key) if a.cert else create_certificate(folder,a.bind)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(cp),str(kp))
        password = secrets.token_hex(12)
        session = Session(a,password)
        server = Server((a.bind,a.port), Handler)
        server.context,server.session = context,session
        ftp = None
        running = False
        try:
            if a.deploy:
                shutil.copyfile(a.wav,media/'custom.wav')
                ftp = ftp_server(a,media,password)
                threading.Thread(target=ftp.serve_forever,kwargs={'timeout':0.5,'handle_exit':False},daemon=True).start()
            threading.Thread(target=server.serve_forever,daemon=True).start()
            running = True
            print(f'DLS HTTPS: {a.bind}:{a.port}; only {a.phone} allowed')
            if not a.cert: print('Using temporary self-signed TLS certificate; phone may reject it.')
            print('Mode:', 'DEPLOY (not armed)' if a.deploy else 'PROBE (CleanUp only)')
            print('Configure DLS on only your test phone first, if permitted; keep existing security mode.')
            print('Commands: c = ContactMe; d = arm one import + ContactMe (deploy mode only); q = quit')
            while True:
                cmd = input('> ').strip().lower()
                if cmd == 'q': break
                if cmd == 'c': contact(a)
                elif cmd == 'd' and a.deploy:
                    if session.sent: print('Deployment already sent; restart to retry after checking status.'); continue
                    if input('Send one ringtone import to '+a.phone+'? Type YES: ') == 'YES':
                        session.arm(); contact(a)
                else: print('Use c, d (deploy only) or q.')
        except (KeyboardInterrupt, EOFError): pass
        finally:
            # shutdown only when serve_forever was started.
            if running:
                server.shutdown()
            server.server_close()
            if ftp: ftp.close_all()

if __name__ == '__main__': main()
