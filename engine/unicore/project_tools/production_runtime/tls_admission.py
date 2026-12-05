"""Opaque-TLS admission policy only. No I/O or decrypting TLS/application data.

Production egress is hard-disabled. Connector injection exists only for explicit
synthetic tests. SNI checking cannot enforce encrypted HTTP Host/path/account type.
"""
from dataclasses import dataclass
import struct
from .auth_network_recipe import parse_connect, validated_ips

MAX_HELLO=65536

class NeedMore(ValueError): pass
class Denied(ValueError): pass


def _u16(b):return int.from_bytes(b,'big')


def _vector(data,pos,width):
    if pos+width>len(data):raise Denied('truncated vector')
    size=int.from_bytes(data[pos:pos+width],'big');pos+=width
    if pos+size>len(data):raise Denied('truncated vector data')
    return data[pos:pos+size],pos+size


def client_hello_sni(wire):
    """Parse bounded fragmented TLS records through one complete ClientHello.

Returns (exact ASCII SNI, bytes_consumed). Rejects extra handshake bytes in the
same record. Caller must cap deadline/buffering; no upstream connection precedes
this check. No TLS certificate substitution or plaintext application access.
"""
    if type(wire) is not bytes or len(wire)>MAX_HELLO:raise Denied('hello bound')
    pos=0;handshake=b'';needed=None
    while True:
        if pos+5>len(wire):raise NeedMore('TLS record header')
        kind,major,minor,length=struct.unpack('!BBBH',wire[pos:pos+5]);pos+=5
        if kind!=22 or major!=3 or minor not in (1,2,3) or not 1<=length<=18432:raise Denied('TLS record type/version/bound')
        if pos+length>len(wire):raise NeedMore('TLS record data')
        handshake+=wire[pos:pos+length];pos+=length
        if len(handshake)>MAX_HELLO:raise Denied('handshake bound')
        if len(handshake)>=4:
            if handshake[0]!=1:raise Denied('expected ClientHello')
            needed=4+int.from_bytes(handshake[1:4],'big')
            if needed>MAX_HELLO or needed<42:raise Denied('ClientHello size')
            if len(handshake)>needed:raise Denied('extra handshake')
            if len(handshake)==needed:break
    body=handshake[4:]
    if body[:2] not in (b'\x03\x03',b'\x03\x02',b'\x03\x01'):raise Denied('ClientHello legacy version')
    p=34
    session,p=_vector(body,p,1)
    if len(session)>32:raise Denied('session ID')
    ciphers,p=_vector(body,p,2)
    if not ciphers or len(ciphers)%2:raise Denied('cipher list')
    compression,p=_vector(body,p,1)
    if compression!=b'\0':raise Denied('unsupported compression')
    extensions,p=_vector(body,p,2)
    if p!=len(body):raise Denied('trailing ClientHello bytes')
    seen=set();sni=None;p=0
    while p<len(extensions):
        if p+4>len(extensions):raise Denied('extension header')
        kind=_u16(extensions[p:p+2]);p+=2
        value,p=_vector(extensions,p,2)
        if kind in seen:raise Denied('duplicate extension')
        seen.add(kind)
        if kind==0xfe0d:raise Denied('ECH not admitted')
        if kind==0:
            names,end=_vector(value,0,2)
            if end!=len(value) or len(names)<3 or names[0]!=0:raise Denied('SNI schema')
            name,end=_vector(names,1,2)
            if end!=len(names):raise Denied('multiple SNI names')
            try:sni=name.decode('ascii')
            except UnicodeError:raise Denied('SNI ASCII')
    if not sni:raise Denied('SNI required')
    return sni,pos


@dataclass(frozen=True)
class Admitted:
    hostname: str
    port: int
    addresses: tuple
    hello_bytes: int


def admit(header,wire,phase,resolved_addresses):
    host,port=parse_connect(header,phase)
    sni,consumed=client_hello_sni(wire)
    if sni!=host:raise Denied('CONNECT/SNI mismatch')
    return Admitted(host,port,validated_ips(resolved_addresses),consumed)


def production_connector(*args,**kwargs):
    raise Denied('production egress disabled; independent acceptance required')


class SyntheticConnector:
    """Explicit TEST ONLY seam. Does not perform DNS or public network access."""
    def __init__(self,callback):self.callback=callback
    def open(self,admission):return self.callback(admission)


def open_admitted(header,wire,phase,resolved_addresses,*,test_connector=None):
    admission=admit(header,wire,phase,resolved_addresses)
    if test_connector is None:return production_connector(admission)
    if type(test_connector) is not SyntheticConnector:raise Denied('explicit synthetic connector required')
    return test_connector.open(admission)


def verify_peer(sock, expected_numeric_ip, expected_port):
    """Validate the connected peer before forwarding any TLS bytes.

No DNS lookup occurs here. Production caller must supply an address from its
validated answer set, not a hostname. Synthetic tests must label loopback peers.
"""
    import ipaddress
    if type(expected_port) is not int or not 1<=expected_port<=65535:
        raise Denied('peer port')
    expected=ipaddress.ip_address(expected_numeric_ip)
    try:
        peer=sock.getpeername()
        if type(peer) is not tuple or len(peer) not in (2,4) or type(peer[1]) is not int:
            raise ValueError()
        actual=ipaddress.ip_address(peer[0])
        if actual!=expected or peer[1]!=expected_port:raise ValueError()
    except (OSError,ValueError,TypeError):
        raise Denied('peer identity mismatch') from None
    return True
