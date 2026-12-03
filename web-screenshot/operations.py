"""
Copyright start
MIT License
Copyright (c) 2026 Fortinet Inc
Copyright end
"""

import base64
import io
import ipaddress
import os
import os.path
import re
import socket
import tempfile
import time
import subprocess
from subprocess import Popen
from urllib.parse import urlparse
from PIL import Image
from connectors.core.connector import get_logger, ConnectorError
from integrations.crudhub import make_request, make_file_upload_request

logger = get_logger('web-screenshot')

# Allowed characters per URL component (RFC 3986 subsets). Deliberately
# EXCLUDES quotes, backticks, backslash, angle brackets, pipes and any
# whitespace/control characters, so a crafted URL can never break out of
# an argument or smuggle shell metacharacters.
_NETLOC_CHARS = re.compile(r'^[A-Za-z0-9.@:_\-\[\]%~]+$')
_PATH_CHARS = re.compile(r'^[A-Za-z0-9._~!$&*+,;=:@/%()-]*$')


def _is_public_address(host):
    """Resolve the URL host and reject anything that is not a public
    (globally routable) address. Blocks loopback, RFC1918 private ranges,
    link-local (including cloud metadata at 169.254.169.254), and other
    reserved/IANA-special ranges, in both IPv4 and IPv6, and whether the
    host is given as a hostname, or a hex/octal/decimal-encoded IP.
    """
    # If the host is already a literal IP, validate it directly.
    try:
        addr = ipaddress.ip_address(host)
        return not (addr.is_private or addr.is_loopback or addr.is_link_local
                    or addr.is_reserved or addr.is_multicast or addr.is_unspecified)
    except ValueError:
        pass

    # Hostname: resolve it and check every address it maps to. Checking all
    # results defeats DNS rebinding tricks that return one public and one
    # private address.
    try:
        addrinfos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ConnectorError("Unable to resolve URL host {0}".format(host))
    for addrinfo in addrinfos:
        ip = ipaddress.ip_address(addrinfo[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local \
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True


def create_file(file_name, file_content, file_type):
    try:
        response = make_file_upload_request(file_name, file_content, file_type)
        logger.info(f"File upload complete {str(response)}")
        return response
    except Exception as e:
        logger.exception("An exception occurred {0}".format(e))
        raise ConnectorError("{0}".format(e))


def create_attachment(file_resp, desc):
    try:
        file_id = file_resp.get("@id")
        file_name = file_resp.get("filename")
        response = make_request('/api/3/attachments', 'POST',
                                {'name': file_name, 'file': file_id, 'description': desc})
        logger.info(f"File attachment complete {str(response)}")
        return response
    except Exception as e:
        logger.exception("An exception occurred {0}".format(e))
        raise ConnectorError("{0}".format(e))


def _validate_url(url):
    """Validate the user-supplied URL to prevent OS command injection.

    Only http/https URLs are accepted, and every component of the URL is
    checked against a conservative character whitelist that excludes
    quotes, backticks, backslash, shell metacharacters and all control
    characters. This is a defense-in-depth check on top of running the
    subprocess without a shell (see take_screenshot below).
    """
    if not url:
        raise ConnectorError("URL is required")
    # Reject any control characters or whitespace in the URL as a whole.
    if re.search(r'[\x00-\x20\x7f-\x9f]', url):
        raise ConnectorError("Invalid characters in URL")
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ConnectorError("URL must start with http:// or https://")
    if not parsed.netloc:
        raise ConnectorError("URL must include a host")
    # SSRF protection: resolve the host and reject internal/private targets
    # (loopback, RFC1918, link-local/cloud metadata, reserved ranges).
    hostname = parsed.hostname
    if not hostname:
        raise ConnectorError("URL must include a host")
    if not _is_public_address(hostname):
        raise ConnectorError(
            "Requests to internal, private, loopback or link-local addresses "
            "are not allowed")
    # Whitelist the characters allowed in each remaining component.
    if not _NETLOC_CHARS.match(parsed.netloc):
        raise ConnectorError("Invalid characters in URL host")
    if not _PATH_CHARS.match(parsed.path or ''):
        raise ConnectorError("Invalid characters in URL path")
    if parsed.query and not _PATH_CHARS.match(parsed.query):
        raise ConnectorError("Invalid characters in URL query")
    if parsed.fragment and not _PATH_CHARS.match(parsed.fragment):
        raise ConnectorError("Invalid characters in URL fragment")
    return url


def take_screenshot(config, params):
    binary = config.get("path").strip()
    url = params.get("url").strip()
    if not url.startswith('http'):
        url = f"http://{url}"
    url = _validate_url(url)
    width = config.get("width")
    height = config.get("height")
    t_width = config.get("t_width")
    t_height = config.get("t_height")
    tmp_name = f"{next(tempfile._get_candidate_names())}.png"
    tmp_path = f"/tmp/{tmp_name}"
    if "chrome" not in binary.lower():
        raise ConnectorError("Unable to find chrome binary")

    # Build the command as an argument list and run it WITHOUT a shell.
    # Passing a list (instead of a flattened, shell-interpreted string)
    # ensures the URL is treated as a single argument by the browser and
    # can never be interpreted as shell metacharacters.
    cmd = [binary,
           "--ignore-certificate-errors",
           # "--no-sandbox",
           "--incognito",
           "--disable-gpu",
           "--allow-running-insecure-content",
           "--disable-web-security",
           "--headless",
           "--virtual-time-budget=10000",
           f"--window-size={width},{height}",
           f"--screenshot={tmp_path}",
           url]
    try:
        proc = Popen(cmd)
        try:
            proc.communicate(timeout=1000)
        except subprocess.TimeoutExpired as e:
            proc.kill()
            raise ConnectorError("Process exited with timeout.{0}".format(e))
        except subprocess.SubprocessError as e:
            raise ConnectorError("Process exited with non-zero value.{0}".format(e))

        with open(tmp_path, mode='rb') as file:
            tmp_content = file.read()
        file_object = create_file(tmp_name, tmp_content, "png")
        tmp_image = Image.open(io.BytesIO(tmp_content))
        tmp_image_resize = tmp_image.resize((t_width, t_height))  # x, y
        buffer = io.BytesIO()
        tmp_image_resize.save(buffer, format="PNG")
        tmp_image_resize_base64 = base64.b64encode(buffer.getvalue())
        tmp_image_resize_base64 = tmp_image_resize_base64.decode('utf-8')
        desc = f"<img src=\"data:image/png;base64, {tmp_image_resize_base64}\" width=\"{t_width}\" height=\"{t_height}\"> <br>|Screenshot for {url} at {time.strftime('%m/%d/%Y %H:%M:%S', time.localtime())}"
        attachment_object = create_attachment(file_object, desc)
    except Exception as e:
        logger.exception("An exception occurred {0}".format(e))
        raise ConnectorError("{0}".format(e))
    finally:
        if os.path.exists(tmp_path): os.remove(tmp_path)
    return attachment_object


def _check_health(config):
    binary = config.get("path").strip()
    if not os.path.exists(binary):
        raise ConnectorError("Invalid Chrome path {0}".format(binary))


operations = {
    'take_screenshot': take_screenshot
}
