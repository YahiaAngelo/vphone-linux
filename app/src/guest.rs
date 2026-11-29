//! vphoned's HTTP/1.1 transport over QEMU's Windows AF_UNIX vsock bridge.

use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use socket2::{Domain, SockAddr, Socket, Type};
use std::{fs, io, thread};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const RESPONSE_CAP: usize = 64 * 1024 * 1024;
const HEADER_CAP: usize = 64 * 1024;
const ACCESSIBILITY: &str = "com.apple.Accessibility";
const GLASS_KEY: &str = "EnhancedBackgroundContrastEnabled";

#[derive(Debug)]
struct VsockRefused;

impl std::fmt::Display for VsockRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("guest vsock port 1339 refused the connection")
    }
}

impl std::error::Error for VsockRefused {}

pub(crate) fn port_refused(error: &io::Error) -> bool {
    error.get_ref().is_some_and(|source| source.is::<VsockRefused>())
}

pub struct Guest<'a> {
    path: &'a Path,
    cancel: Option<&'a AtomicBool>,
}

// For UI jobs, let cancelling close the connection without truncating a response or restarting
// an in-flight request when an individual Winsock read times out.
struct Wire<'a> {
    socket: TcpStream,
    deadline: Instant,
    cancel: Option<&'a AtomicBool>,
}

pub fn cancelled(cancel: Option<&AtomicBool>) -> io::Result<()> {
    if cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
        Err(io::Error::new(io::ErrorKind::Interrupted, "cancelled"))
    } else {
        Ok(())
    }
}

impl Wire<'_> {
    fn transfer(&mut self, mut op: impl FnMut(&mut TcpStream) -> io::Result<usize>) -> io::Result<usize> {
        loop {
            // Do not use Interrupted for cancellation here: Read::read_exact / write_all retry it.
            if self.cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
                return Err(io::Error::other("cancelled"));
            }
            if Instant::now() >= self.deadline {
                return Err(io::Error::new(io::ErrorKind::TimedOut, "vphoned request timed out"));
            }
            let result = op(&mut self.socket);
            if matches!(&result, Err(e) if matches!(e.kind(), io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock)) {
                continue;
            }
            return result;
        }
    }
}
impl Read for Wire<'_> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> { self.transfer(|s| s.read(buf)) }
}
impl Write for Wire<'_> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> { self.transfer(|s| s.write(buf)) }
    fn flush(&mut self) -> io::Result<()> { Ok(()) }
}

fn line(reader: &mut impl BufRead, dest: &mut Vec<u8>, limit: usize) -> io::Result<()> {
    dest.clear();
    reader.take(limit as u64).read_until(b'\n', dest)?;
    if dest.last() != Some(&b'\n') {
        return Err(io::Error::other("missing or oversized vphoned response line"));
    }
    Ok(())
}

impl<'a> Guest<'a> {
    pub fn new(path: &'a Path) -> Self { Self { path, cancel: None } }
    pub fn with_cancel(self, cancel: &'a AtomicBool) -> Self { Self { cancel: Some(cancel), ..self } }

    fn connect(&self, timeout: Duration) -> io::Result<BufReader<Wire<'a>>> {
        cancelled(self.cancel)?;
        let deadline = Instant::now() + timeout;
        let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
        socket.connect(&SockAddr::unix(self.path)?)?;
        let step = timeout.min(if self.cancel.is_some() { Duration::from_millis(250) } else { timeout });
        let step = step.max(Duration::from_millis(1));
        socket.set_read_timeout(Some(step))?;
        socket.set_write_timeout(Some(step))?;
        let mut wire = Wire { socket: socket.into(), deadline, cancel: self.cancel };
        wire.write_all(b"CONNECT 1339\n")?;
        let mut response = BufReader::new(wire);
        let mut hello = Vec::with_capacity(64);
        // virtio-vsock-uds closes the connection without "OK" (or resets it) when the guest refuses
        // the port, as it does while nothing listens there, or does not answer within 5 s.
        let refused = || io::Error::new(io::ErrorKind::ConnectionRefused, VsockRefused);
        let read = (&mut response).take(64).read_until(b'\n', &mut hello);
        match read {
            Ok(_) if hello.starts_with(b"OK ") && hello.ends_with(b"\n") => Ok(response),
            Ok(_) if hello.is_empty() => Err(refused()),
            Ok(_) => Err(io::Error::new(io::ErrorKind::InvalidData, "invalid vphoned vsock handshake")),
            Err(e) if hello.is_empty()
                && matches!(e.kind(), io::ErrorKind::ConnectionReset | io::ErrorKind::ConnectionAborted) => Err(refused()),
            Err(e) => Err(e),
        }
    }

    fn request(&self, method: &str, path: &str, body: Option<(&str, u64, &mut dyn Read)>, timeout: Duration) -> io::Result<Value> {
        let mut response = self.connect(timeout)?;
        let wire = response.get_mut();
        let mut head = format!("{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n");
        if let Some((kind, length, _)) = &body {
            use std::fmt::Write as _;
            write!(head, "Content-Type: {kind}\r\nContent-Length: {length}\r\n").unwrap();
        }
        head.push_str("\r\n");
        wire.write_all(head.as_bytes())?;
        if let Some((_, length, body)) = body {
            if io::copy(&mut body.take(length), wire)? != length {
                return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "vphoned request body was truncated"));
            }
        }
        read_response(&mut response, path)
    }

    pub fn healthy(&self, timeout: Duration) -> io::Result<bool> {
        Ok(self.request("GET", "/v1/health", None, timeout)?["status"].as_str() == Some("ok"))
    }

    pub(crate) fn clock_capabilities(&self, timeout: Duration) -> io::Result<(bool, bool)> {
        let report = self.request("GET", "/v1/health", None, timeout)?;
        if report["status"].as_str() != Some("ok") { return Err(io::Error::other("vphoned is not ready")); }
        let caps = report["capabilities"].as_array().ok_or_else(|| io::Error::other("missing vphoned capabilities"))?;
        Ok((caps.iter().any(|v| v == "clock"), caps.iter().any(|v| v == "timezone")))
    }

    pub fn rpc(&self, method: &str, params: Value, timeout: Duration) -> io::Result<Value> {
        let body = serde_json::to_vec(&json!({"method": method, "id": 1, "params": params})).map_err(io::Error::other)?;
        let mut reply = self.request("POST", "/v1/rpc", Some(("application/json", body.len() as u64, &mut body.as_slice())), timeout)
            .map_err(|e| io::Error::new(e.kind(), format!("{method}: {e}")))?;
        reply.as_object_mut().and_then(|o| o.remove("result"))
            .ok_or_else(|| io::Error::other(format!("{method}: missing result")))
    }

    pub fn lock(&self, timeout: Duration) -> io::Result<Value> {
        Ok(self.rpc("device.snapshot", json!({}), timeout)?["lock"].take())
    }

    pub fn screenshot(&self, dest: &Path) -> io::Result<()> {
        let frame = self.rpc("screen.screenshot", json!({}), Duration::from_secs(120))?;
        let encoded = frame["data"].as_str().ok_or_else(|| io::Error::other("missing screenshot data"))?;
        let bytes = STANDARD.decode(encoded).map_err(io::Error::other)?;
        match frame["mime_type"].as_str() {
            Some("image/jpeg") => {
                let image = image::load_from_memory_with_format(&bytes, image::ImageFormat::Jpeg).map_err(io::Error::other)?;
                image.save_with_format(dest, image::ImageFormat::Png).map_err(io::Error::other)
            }
            Some("image/png") => fs::write(dest, bytes),
            kind => Err(io::Error::other(format!("unsupported screenshot MIME type: {kind:?}"))),
        }
    }

    pub fn install(&self, path: &Path) -> io::Result<String> {
        let timeout = Duration::from_secs(600);
        let mut archive = fs::File::open(path)?;
        let metadata = archive.metadata()?;
        if !metadata.is_file() || metadata.len() == 0 {
            return Err(io::Error::other("empty or invalid IPA archive"));
        }
        let guest = format!("/var/root/Library/Caches/warwin-{}.ipa", crate::vm_config::nonce()?);
        let result = (|| {
            self.request("PUT", &format!("/v1/files/content?path={guest}"),
                Some(("application/octet-stream", metadata.len(), &mut archive)), timeout)?;
            self.rpc("apps.install", json!({"path": guest}), timeout)
        })();
        let installed = match result {
            Ok(info) => info,
            Err(e) => {
                // A failed install can leave the staged upload in the cache.
                if cancelled(self.cancel).is_ok() {
                    let _ = self.rpc("files.remove", json!({"path": guest, "force": true}), Duration::from_secs(5));
                }
                return Err(e);
            }
        };
        let id = installed["bundle_id"].as_str().ok_or_else(|| io::Error::other("apps.install returned no bundle ID"))?;
        Ok(id.to_string())
    }

    /// Wait until Launch Services can resolve this app; return whether iOS reports it encrypted.
    pub(crate) fn wait_for_app(&self, bundle: &str, timeout: Duration) -> io::Result<bool> {
        let deadline = Instant::now() + timeout;
        loop {
            cancelled(self.cancel)?;
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(io::Error::new(io::ErrorKind::TimedOut, "iOS has not listed the installed app yet"));
            }
            if let Ok(info) = self.rpc("apps.info", json!({"bundle_id": bundle}), remaining.min(Duration::from_secs(4)))
                && info["bundle_id"].as_str() == Some(bundle)
                && info["bundle_path"].as_str().is_some_and(|path| !path.is_empty())
            {
                return Ok(info["encrypted"].as_bool() == Some(true));
            }
            thread::sleep(deadline.saturating_duration_since(Instant::now()).min(Duration::from_millis(500)));
        }
    }

    pub fn glass_enabled(&self) -> io::Result<bool> {
        let result = self.rpc("settings.get", json!({"domain":ACCESSIBILITY,"key":GLASS_KEY}), Duration::from_secs(30))?;
        let value = &result["value"];
        Ok(value.is_null() || value.as_bool() == Some(false) || value.as_i64() == Some(0))
    }

    pub fn toggle_glass(&self) -> io::Result<bool> {
        let enable = !self.glass_enabled()?;
        let timeout = Duration::from_secs(30);
        let mut settings = json!({"domain":ACCESSIBILITY,"key":GLASS_KEY});
        if enable {
            self.rpc("settings.delete", settings, timeout)?;
        } else {
            settings["type"] = json!("int");
            settings["value"] = json!(1);
            self.rpc("settings.set", settings, timeout)?;
        }
        for name in ["com.apple.accessibility.cache.enhance.background.contrast", "com.apple.accessibility.enhance.background.contrast.status"] {
            self.rpc("notify.post", json!({"name":name}), timeout)?;
        }
        let reply = self.rpc("system.respring", json!({"force":true}), Duration::from_secs(90))?;
        if reply["restarted"].as_bool() != Some(true) {
            return Err(io::Error::other(format!("SpringBoard did not restart: {reply}")));
        }
        Ok(enable)
    }

    pub fn swipe_edge(&self, timeout: Duration, until: Option<Instant>) -> io::Result<()> {
        // Leave time to release the contact even when a move runs into the boot deadline.
        let release = Duration::from_millis(250);
        let touch = |phase: &str, i| {
            let wait = until.map_or(timeout, |end| timeout.min(end.saturating_duration_since(Instant::now()).saturating_sub(release)));
            if wait.is_zero() { return Err(io::Error::new(io::ErrorKind::TimedOut, "edge swipe timed out")); }
            self.rpc("input.touch", json!({"phase":phase,"x":0.5,"y":swipe_y(i),"edge":2}), wait)
        };
        touch("down", 0)?;
        let moves = || -> io::Result<()> {
            for i in 1..=12 {
                thread::sleep(Duration::from_millis(30));
                touch("move", i)?;
            }
            Ok(())
        };
        let result = moves();
        let cleanup = Guest::new(self.path);
        let (guest, timeout) = if cancelled(self.cancel).is_ok() {
            (self, until.map_or(timeout, |end| timeout.min(end.saturating_duration_since(Instant::now()).max(release))))
        } else {
            (&cleanup, release)
        };
        let up = guest.rpc("input.touch", json!({"phase":"up","x":0.5,"y":swipe_y(12),"edge":2}), timeout);
        result.and(up.map(|_| ()))
    }
}

pub fn swipe_y(i: u32) -> f64 { 0.97 - (0.97 - 0.38) * f64::from(i) / 12.0 }

fn read_response(reader: &mut impl BufRead, path: &str) -> io::Result<Value> {
    let mut buf = Vec::with_capacity(256);
    line(reader, &mut buf, 4096)?;
    let status = std::str::from_utf8(&buf).ok().and_then(|line| {
        let mut parts = line.split_ascii_whitespace();
        (parts.next()? == "HTTP/1.1").then(|| parts.next()?.parse::<u16>().ok()).flatten()
    }).ok_or_else(|| io::Error::other("missing or invalid vphoned HTTP status"))?;
    let mut remaining = HEADER_CAP;
    let mut length = None;
    loop {
        line(reader, &mut buf, remaining)?;
        if buf == b"\r\n" { break; }
        remaining -= buf.len();
        let line = std::str::from_utf8(&buf).ok().and_then(|s| s.strip_suffix("\r\n"))
            .and_then(|s| s.split_once(':')).ok_or_else(|| io::Error::other("invalid vphoned HTTP header"))?;
        if line.0.eq_ignore_ascii_case("content-length") {
            if length.is_some() { return Err(io::Error::other("duplicate vphoned Content-Length")); }
            length = Some(line.1.trim().parse::<usize>().map_err(io::Error::other)?);
        }
    }
    let length = length.filter(|n| *n <= RESPONSE_CAP).ok_or_else(|| io::Error::other("missing or oversized vphoned Content-Length"))?;
    let mut payload = vec![0; length];
    reader.read_exact(&mut payload)?;
    let answer: Value = serde_json::from_slice(&payload).map_err(io::Error::other)?;
    if !answer.is_object() { return Err(io::Error::other("expected a vphoned JSON object")); }
    if status != 200 || answer.get("error").is_some() {
        return Err(io::Error::other(format!("{path}: {} (HTTP {status})", answer.get("error").unwrap_or(&answer))));
    }
    Ok(answer)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_exactly_the_http_body() {
        let mut response = &b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n{\"result\":1}trailing"[..];
        assert_eq!(read_response(&mut response, "/").unwrap()["result"], 1);
        assert_eq!(response, b"trailing");
    }

    #[test]
    fn rejects_truncated_body_and_duplicate_length() {
        for mut frame in [
            &b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n{}"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\ncontent-length: 2\r\n\r\n{}"[..],
        ] {
            assert!(read_response(&mut frame, "/").is_err());
        }
    }

    #[test]
    fn windows_vsock_transport_handles_a_delayed_reply() {
        let dir = std::env::current_dir().unwrap();
        let path = dir.join(format!(".v-{}.sock", crate::vm_config::nonce().unwrap()));
        struct Endpoint(std::path::PathBuf);
        impl Drop for Endpoint {
            fn drop(&mut self) { let _ = fs::remove_file(&self.0); }
        }
        let endpoint = Endpoint(path);
        let listener = Socket::new(Domain::UNIX, Type::STREAM, None).unwrap();
        listener.bind(&SockAddr::unix(&endpoint.0).unwrap()).unwrap();
        listener.listen(1).unwrap();
        let server = thread::spawn(move || {
            let (sock, _) = listener.accept().unwrap();
            sock.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            let mut wire = BufReader::new(TcpStream::from(sock));
            let mut input = String::new();
            wire.read_line(&mut input).unwrap();
            assert_eq!(input, "CONNECT 1339\n");
            wire.get_mut().write_all(b"OK 7\n").unwrap();
            input.clear();
            wire.read_line(&mut input).unwrap();
            assert_eq!(input, "GET /v1/health HTTP/1.1\r\n");
            while input != "\r\n" {
                input.clear();
                assert_ne!(wire.read_line(&mut input).unwrap(), 0);
            }
            thread::sleep(Duration::from_millis(550));
            wire.get_mut().write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{\"status\":\"ok\"}").unwrap();
        });
        let cancel = AtomicBool::new(false);
        let result = Guest::new(&endpoint.0).with_cancel(&cancel).healthy(Duration::from_secs(3));
        server.join().unwrap();
        assert!(result.unwrap());
    }

    #[test]
    fn install_waits_for_the_exact_app_after_a_delayed_registration() {
        let path = std::env::current_dir().unwrap().join(format!(".v-{}.sock", crate::vm_config::nonce().unwrap()));
        let listener = Socket::new(Domain::UNIX, Type::STREAM, None).unwrap();
        listener.bind(&SockAddr::unix(&path).unwrap()).unwrap();
        listener.listen(1).unwrap();
        listener.set_nonblocking(true).unwrap();
        let server = thread::spawn(move || {
            for (status, reply) in [
                ("400 Bad Request", json!({"error":{"message":"app not found"}})),
                ("200 OK", json!({"result":{"bundle_id":"example.other","bundle_path":"/Other.app"}})),
                ("200 OK", json!({"result":{"bundle_id":"example.app","bundle_path":"/Example.app","encrypted":true}})),
            ] {
                let deadline = Instant::now() + Duration::from_secs(3);
                let (socket, _) = loop {
                    match listener.accept() {
                        Ok(connection) => break connection,
                        Err(e) if e.kind() == io::ErrorKind::WouldBlock && Instant::now() < deadline => {
                            thread::sleep(Duration::from_millis(10));
                        }
                        Err(e) => panic!("no app-info request: {e}"),
                    }
                };
                let mut wire = BufReader::new(TcpStream::from(socket));
                wire.get_ref().set_nonblocking(false).unwrap();
                wire.get_ref().set_read_timeout(Some(Duration::from_secs(2))).unwrap();
                let mut line = String::new();
                wire.read_line(&mut line).unwrap();
                assert_eq!(line, "CONNECT 1339\n");
                wire.get_mut().write_all(b"OK 7\n").unwrap();
                let mut len = None;
                loop {
                    line.clear();
                    assert_ne!(wire.read_line(&mut line).unwrap(), 0);
                    if line == "\r\n" { break; }
                    if let Some(size) = line.strip_prefix("Content-Length: ") {
                        len = Some(size.trim().parse::<usize>().unwrap());
                    }
                }
                let mut body = vec![0; len.unwrap()];
                wire.read_exact(&mut body).unwrap();
                let query: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(query["method"], "apps.info");
                assert_eq!(query["params"]["bundle_id"], "example.app");
                let body = reply.to_string();
                write!(wire.get_mut(), "HTTP/1.1 {status}\r\nContent-Length: {}\r\n\r\n{body}", body.len()).unwrap();
            }
        });
        let result = Guest::new(&path).wait_for_app("example.app", Duration::from_secs(3));
        server.join().unwrap();
        let _ = fs::remove_file(path);
        assert!(result.unwrap());
    }

    #[test]
    fn boot_retry_distinguishes_refusal_from_host_and_http_failures() {
        let path = std::env::current_dir().unwrap()
            .join(format!(".v-{}.sock", crate::vm_config::nonce().unwrap()));
        let g = Guest::new(&path);
        let wait = Duration::from_secs(2);
        assert!(!port_refused(&g.healthy(wait).unwrap_err()), "no host listener");

        let listener = Socket::new(Domain::UNIX, Type::STREAM, None).unwrap();
        listener.bind(&SockAddr::unix(&path).unwrap()).unwrap();
        listener.listen(1).unwrap();
        let server = thread::spawn(move || {
            for answer in [None, Some(b"broken handshake\n" as &[u8]),
                Some(b"OK 7\nHTTP/1.1 503 Service Unavailable\r\nContent-Length: 2\r\n\r\n{}")] {
                let (sock, _) = listener.accept().unwrap();
                let mut wire = BufReader::new(TcpStream::from(sock));
                wire.get_ref().set_read_timeout(Some(Duration::from_secs(2))).unwrap();
                let mut line = String::new();
                wire.read_line(&mut line).unwrap();
                assert_eq!(line, "CONNECT 1339\n");
                if let Some(answer) = answer {
                    if answer.starts_with(b"OK ") {
                        wire.get_mut().write_all(b"OK 7\n").unwrap();
                        loop {
                            line.clear();
                            assert_ne!(wire.read_line(&mut line).unwrap(), 0);
                            if line == "\r\n" { break; }
                        }
                        wire.get_mut().write_all(&answer[5..]).unwrap();
                    } else {
                        wire.get_mut().write_all(answer).unwrap();
                    }
                }
            }
        });
        let refused = g.healthy(wait).unwrap_err();
        let malformed = g.healthy(wait).unwrap_err();
        let http = g.healthy(wait).unwrap_err();
        server.join().unwrap();
        let _ = fs::remove_file(&path);
        assert!(port_refused(&refused), "{refused}");
        assert!(!port_refused(&malformed), "{malformed}");
        assert!(!port_refused(&http) && http.to_string().contains("HTTP 503"), "{http}");
    }
}
