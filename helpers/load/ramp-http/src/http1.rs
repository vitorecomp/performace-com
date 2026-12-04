//! Zero-allocation-hot-path HTTP/1.1 wire client and response parser.

use crate::config::{RequestConfig, TargetConfig};
use serde::{Deserialize, Serialize};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

const MAX_HEADER_BYTES: usize = 64 * 1024;
const MAX_CHUNKED_BUF_BYTES: usize = 16 * 1024 * 1024;
const MAX_HEADERS: usize = 64;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ResponseSample {
    pub status: u16,
    pub headers_bytes: usize,
    pub body_bytes: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HttpResponse {
    pub status: u16,
    pub headers_bytes: usize,
    pub body_bytes: usize,
    pub bytes_in: usize,
    pub should_close: bool,
}

#[derive(Debug)]
pub enum HttpError {
    Io(std::io::Error),
    Parse(String),
    UnexpectedEof,
    HeaderTooLarge,
}

impl std::fmt::Display for HttpError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Io(e) => write!(f, "I/O error: {e}"),
            Self::Parse(msg) => write!(f, "HTTP parse error: {msg}"),
            Self::UnexpectedEof => write!(f, "unexpected EOF while reading HTTP response"),
            Self::HeaderTooLarge => write!(f, "HTTP response headers exceed {MAX_HEADER_BYTES} bytes"),
        }
    }
}

impl std::error::Error for HttpError {}

impl From<std::io::Error> for HttpError {
    fn from(e: std::io::Error) -> Self {
        Self::Io(e)
    }
}

/// Pre-encode the complete HTTP/1.1 request once at startup.
pub fn build_request_bytes(target: &TargetConfig, req: &RequestConfig, body: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(256 + body.len());
    out.extend_from_slice(req.method.as_bytes());
    out.push(b' ');
    out.extend_from_slice(req.path.as_bytes());
    out.extend_from_slice(b" HTTP/1.1\r\n");

    let has_header = |name: &str| {
        req.headers
            .keys()
            .any(|k| k.eq_ignore_ascii_case(name))
    };

    if !has_header("host") {
        out.extend_from_slice(b"Host: ");
        let host_is_ipv6 = target.host.contains(':') && !target.host.starts_with('[');
        if host_is_ipv6 {
            out.push(b'[');
            out.extend_from_slice(target.host.as_bytes());
            out.push(b']');
        } else {
            out.extend_from_slice(target.host.as_bytes());
        }
        if target.port != 80 {
            out.push(b':');
            out.extend_from_slice(target.port.to_string().as_bytes());
        }
        out.extend_from_slice(b"\r\n");
    }

    if !has_header("connection") {
        out.extend_from_slice(b"Connection: keep-alive\r\n");
    }

    if !has_header("user-agent") {
        out.extend_from_slice(concat!("User-Agent: ramp-http/", env!("CARGO_PKG_VERSION"), "\r\n").as_bytes());
    }

    for (k, v) in &req.headers {
        out.extend_from_slice(k.as_bytes());
        out.extend_from_slice(b": ");
        out.extend_from_slice(v.as_bytes());
        out.extend_from_slice(b"\r\n");
    }

    let method_expects_cl = matches!(req.method.as_str(), "POST" | "PUT" | "PATCH");
    if (!body.is_empty() || method_expects_cl) && !has_header("content-length") {
        out.extend_from_slice(b"Content-Length: ");
        out.extend_from_slice(body.len().to_string().as_bytes());
        out.extend_from_slice(b"\r\n");
    }

    out.extend_from_slice(b"\r\n");
    out.extend_from_slice(body);
    out
}

#[derive(Debug, Clone, Copy)]
enum BodyFraming {
    None,
    ContentLength(usize),
    Chunked,
    UntilEof,
}

#[derive(Debug, Clone, Copy)]
struct ParsedHead {
    status: u16,
    head_wire_len: usize,
    headers_bytes: usize,
    framing: BodyFraming,
    should_close: bool,
}

fn try_parse_head(buf: &[u8], is_head_request: bool) -> Result<Option<ParsedHead>, HttpError> {
    let mut headers = [httparse::EMPTY_HEADER; MAX_HEADERS];
    let mut resp = httparse::Response::new(&mut headers);
    let head_wire_len = match resp.parse(buf) {
        Ok(httparse::Status::Complete(n)) => n,
        Ok(httparse::Status::Partial) => return Ok(None),
        Err(e) => return Err(HttpError::Parse(e.to_string())),
    };

    let status = resp
        .code
        .ok_or_else(|| HttpError::Parse("missing HTTP status code".to_string()))?;
    let http10 = resp.version == Some(0);

    let mut content_length: Option<usize> = None;
    let mut is_chunked = false;
    let mut saw_close = false;
    let mut saw_keep_alive = false;
    let mut headers_bytes = 0usize;

    for h in resp.headers.iter() {
        // Count header lines only (`Name: value\r\n`), excluding the status line
        // and the terminating blank line, matching helpers.agent.conformance.
        headers_bytes += h.name.len() + 2 + h.value.len() + 2;
        if h.name.eq_ignore_ascii_case("transfer-encoding") {
            if let Ok(v) = std::str::from_utf8(h.value) {
                for tok in v.split(',') {
                    if tok.trim().eq_ignore_ascii_case("chunked") {
                        is_chunked = true;
                    }
                }
            }
        } else if h.name.eq_ignore_ascii_case("content-length") {
            let s = std::str::from_utf8(h.value)
                .map_err(|_| HttpError::Parse("non-UTF8 Content-Length".to_string()))?
                .trim();
            let cl = s
                .parse::<usize>()
                .map_err(|_| HttpError::Parse(format!("invalid Content-Length '{s}'")))?;
            if let Some(prev) = content_length {
                if prev != cl {
                    return Err(HttpError::Parse("conflicting Content-Length headers".to_string()));
                }
            }
            content_length = Some(cl);
        } else if h.name.eq_ignore_ascii_case("connection") {
            if let Ok(v) = std::str::from_utf8(h.value) {
                for tok in v.split(',') {
                    let t = tok.trim();
                    if t.eq_ignore_ascii_case("close") {
                        saw_close = true;
                    } else if t.eq_ignore_ascii_case("keep-alive") {
                        saw_keep_alive = true;
                    }
                }
            }
        }
    }

    let mut should_close = if http10 { !saw_keep_alive } else { saw_close };

    let framing = if is_head_request
        || (100..200).contains(&status)
        || status == 204
        || status == 304
    {
        BodyFraming::None
    } else if is_chunked {
        BodyFraming::Chunked
    } else if let Some(cl) = content_length {
        BodyFraming::ContentLength(cl)
    } else {
        should_close = true;
        BodyFraming::UntilEof
    };

    Ok(Some(ParsedHead {
        status,
        head_wire_len,
        headers_bytes,
        framing,
        should_close,
    }))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ChunkStep {
    SizeLine,
    ChunkData(usize),
    ChunkDataCrlf,
    Trailers,
    Done,
}

#[derive(Debug)]
struct ChunkedDecoder {
    step: ChunkStep,
    decoded_bytes: usize,
    wire_bytes: usize,
}

impl ChunkedDecoder {
    fn new() -> Self {
        Self {
            step: ChunkStep::SizeLine,
            decoded_bytes: 0,
            wire_bytes: 0,
        }
    }

    /// Consume bytes from `data` starting at `0`, returning how many bytes were consumed.
    fn feed(&mut self, data: &[u8]) -> Result<usize, HttpError> {
        let mut pos = 0usize;
        loop {
            match self.step {
                ChunkStep::Done => return Ok(pos),
                ChunkStep::SizeLine => {
                    let Some(rel_end) = find_crlf(&data[pos..]) else {
                        return Ok(pos);
                    };
                    let line = &data[pos..pos + rel_end];
                    let hex_part = match line.iter().position(|&b| b == b';') {
                        Some(idx) => &line[..idx],
                        None => line,
                    };
                    let hex_str = std::str::from_utf8(hex_part)
                        .map_err(|_| HttpError::Parse("non-UTF8 chunk size".to_string()))?
                        .trim();
                    if hex_str.is_empty() {
                        return Err(HttpError::Parse("empty chunk size".to_string()));
                    }
                    let size = usize::from_str_radix(hex_str, 16).map_err(|_| {
                        HttpError::Parse(format!("invalid hex chunk size '{hex_str}'"))
                    })?;
                    let consumed = rel_end + 2;
                    pos += consumed;
                    self.wire_bytes += consumed;
                    if size == 0 {
                        self.step = ChunkStep::Trailers;
                    } else {
                        self.decoded_bytes += size;
                        self.step = ChunkStep::ChunkData(size);
                    }
                }
                ChunkStep::ChunkData(remaining) => {
                    let avail = data.len() - pos;
                    if avail == 0 {
                        return Ok(pos);
                    }
                    let take = avail.min(remaining);
                    pos += take;
                    self.wire_bytes += take;
                    if take == remaining {
                        self.step = ChunkStep::ChunkDataCrlf;
                    } else {
                        self.step = ChunkStep::ChunkData(remaining - take);
                    }
                }
                ChunkStep::ChunkDataCrlf => {
                    if data.len() - pos < 2 {
                        return Ok(pos);
                    }
                    if &data[pos..pos + 2] != b"\r\n" {
                        return Err(HttpError::Parse("missing CRLF after chunk data".to_string()));
                    }
                    pos += 2;
                    self.wire_bytes += 2;
                    self.step = ChunkStep::SizeLine;
                }
                ChunkStep::Trailers => {
                    let Some(rel_end) = find_crlf(&data[pos..]) else {
                        return Ok(pos);
                    };
                    let consumed = rel_end + 2;
                    pos += consumed;
                    self.wire_bytes += consumed;
                    if rel_end == 0 {
                        self.step = ChunkStep::Done;
                        return Ok(pos);
                    }
                }
            }
        }
    }

    fn is_done(&self) -> bool {
        self.step == ChunkStep::Done
    }
}

#[inline]
fn find_crlf(slice: &[u8]) -> Option<usize> {
    slice.windows(2).position(|w| w == b"\r\n")
}

/// Write a pre-encoded HTTP/1.1 request and read the complete HTTP/1.1 response.
/// `buf` is a reusable scratch buffer (typically initialized to 8 KiB once per client).
pub async fn send_and_read<S>(
    stream: &mut S,
    req_bytes: &[u8],
    buf: &mut Vec<u8>,
    is_head_request: bool,
) -> Result<HttpResponse, HttpError>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    if buf.len() < 8192 {
        buf.resize(8192, 0);
    }

    stream.write_all(req_bytes).await?;

    let mut filled = 0usize;
    let head = loop {
        if filled == buf.len() {
            if buf.len() >= MAX_HEADER_BYTES {
                return Err(HttpError::HeaderTooLarge);
            }
            let new_len = (buf.len() * 2).min(MAX_HEADER_BYTES);
            buf.resize(new_len, 0);
        }
        let n = stream.read(&mut buf[filled..]).await?;
        if n == 0 {
            return Err(HttpError::UnexpectedEof);
        }
        filled += n;
        if let Some(h) = try_parse_head(&buf[..filled], is_head_request)? {
            break h;
        }
        if filled >= MAX_HEADER_BYTES {
            return Err(HttpError::HeaderTooLarge);
        }
    };

    match head.framing {
        BodyFraming::None => Ok(HttpResponse {
            status: head.status,
            headers_bytes: head.headers_bytes,
            body_bytes: 0,
            bytes_in: head.head_wire_len,
            should_close: head.should_close,
        }),
        BodyFraming::ContentLength(cl) => {
            let already_read_body = filled.saturating_sub(head.head_wire_len);
            let mut remaining = cl.saturating_sub(already_read_body);
            while remaining > 0 {
                let to_read = remaining.min(buf.len());
                let n = stream.read(&mut buf[..to_read]).await?;
                if n == 0 {
                    return Err(HttpError::UnexpectedEof);
                }
                remaining -= n;
            }
            Ok(HttpResponse {
                status: head.status,
                headers_bytes: head.headers_bytes,
                body_bytes: cl,
                bytes_in: head.head_wire_len + cl,
                should_close: head.should_close,
            })
        }
        BodyFraming::Chunked => {
            let mut dec = ChunkedDecoder::new();
            // Process body bytes already sitting in buf[head.head_wire_len..filled].
            let mut leftover_len = filled - head.head_wire_len;
            if leftover_len > 0 {
                let consumed = dec.feed(&buf[head.head_wire_len..filled])?;
                let rem = leftover_len - consumed;
                if rem > 0 {
                    buf.copy_within(head.head_wire_len + consumed..filled, 0);
                }
                leftover_len = rem;
            }
            while !dec.is_done() {
                if leftover_len == buf.len() {
                    if buf.len() >= MAX_CHUNKED_BUF_BYTES {
                        return Err(HttpError::Parse("chunk header line too large".to_string()));
                    }
                    let new_len = (buf.len() * 2).min(MAX_CHUNKED_BUF_BYTES);
                    buf.resize(new_len, 0);
                }
                let n = stream.read(&mut buf[leftover_len..]).await?;
                if n == 0 {
                    return Err(HttpError::UnexpectedEof);
                }
                let total = leftover_len + n;
                let consumed = dec.feed(&buf[..total])?;
                let rem = total - consumed;
                if rem > 0 && consumed > 0 {
                    buf.copy_within(consumed..total, 0);
                }
                leftover_len = rem;
            }
            Ok(HttpResponse {
                status: head.status,
                headers_bytes: head.headers_bytes,
                body_bytes: dec.decoded_bytes,
                bytes_in: head.head_wire_len + dec.wire_bytes,
                should_close: head.should_close,
            })
        }
        BodyFraming::UntilEof => {
            let mut body_bytes = filled.saturating_sub(head.head_wire_len);
            loop {
                let n = stream.read(&mut buf[..]).await?;
                if n == 0 {
                    break;
                }
                body_bytes += n;
            }
            Ok(HttpResponse {
                status: head.status,
                headers_bytes: head.headers_bytes,
                body_bytes,
                bytes_in: head.head_wire_len + body_bytes,
                should_close: true,
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;
    use tokio::io::{duplex, AsyncReadExt, AsyncWriteExt};

    #[test]
    fn encodes_get_and_post_requests() {
        let target = TargetConfig {
            scheme: "http".to_string(),
            host: "127.0.0.1".to_string(),
            port: 8080,
        };
        let req = RequestConfig {
            method: "GET".to_string(),
            path: "/hello".to_string(),
            headers: BTreeMap::new(),
            body_b64: None,
        };
        let bytes = build_request_bytes(&target, &req, b"");
        let text = String::from_utf8(bytes).unwrap();
        assert!(text.starts_with("GET /hello HTTP/1.1\r\n"));
        assert!(text.contains("Host: 127.0.0.1:8080\r\n"));
        assert!(text.contains("Connection: keep-alive\r\n"));
        assert!(text.ends_with("\r\n\r\n"));

        let mut hdrs = BTreeMap::new();
        hdrs.insert("Content-Type".to_string(), "application/json".to_string());
        let post = RequestConfig {
            method: "POST".to_string(),
            path: "/items".to_string(),
            headers: hdrs,
            body_b64: None,
        };
        let pbytes = build_request_bytes(&target, &post, br#"{"a":1}"#);
        let ptext = String::from_utf8(pbytes).unwrap();
        assert!(ptext.contains("Content-Length: 7\r\n"));
        assert!(ptext.ends_with("\r\n\r\n{\"a\":1}"));
    }

    #[tokio::test]
    async fn reads_content_length_response_exact_bytes() {
        let (mut client, mut server) = duplex(1024);
        let raw_resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 13\r\n\r\nHello, world!";
        let expected_hdr_len = b"Content-Type: text/plain\r\nContent-Length: 13\r\n".len();

        let srv = tokio::spawn(async move {
            let mut req = [0u8; 256];
            let _ = server.read(&mut req).await.unwrap();
            server.write_all(raw_resp).await.unwrap();
        });

        let mut buf = vec![0u8; 8192];
        let resp = send_and_read(&mut client, b"GET /hello HTTP/1.1\r\nHost: x\r\n\r\n", &mut buf, false)
            .await
            .unwrap();
        srv.await.unwrap();

        assert_eq!(resp.status, 200);
        assert_eq!(resp.headers_bytes, expected_hdr_len);
        assert_eq!(resp.body_bytes, 13);
        assert_eq!(resp.bytes_in, raw_resp.len());
        assert!(!resp.should_close);
    }

    #[tokio::test]
    async fn reads_chunked_response_fragmented_byte_by_byte() {
        let (mut client, mut server) = duplex(64);
        let raw_head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";
        let raw_body = b"5;ext=1\r\nHello\r\n8\r\n, world!\r\n0\r\nX-Trailer: ok\r\n\r\n";

        let srv = tokio::spawn(async move {
            let mut req = [0u8; 256];
            let _ = server.read(&mut req).await.unwrap();
            for &b in raw_head.iter().chain(raw_body.iter()) {
                server.write_all(&[b]).await.unwrap();
            }
        });

        let mut buf = vec![0u8; 8192];
        let resp = send_and_read(&mut client, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", &mut buf, false)
            .await
            .unwrap();
        srv.await.unwrap();

        assert_eq!(resp.status, 200);
        assert_eq!(resp.headers_bytes, b"Transfer-Encoding: chunked\r\n".len());
        assert_eq!(resp.body_bytes, 13);
        assert_eq!(resp.bytes_in, raw_head.len() + raw_body.len());
        assert!(!resp.should_close);
    }

    #[tokio::test]
    async fn reads_204_without_headers_as_zero_header_bytes() {
        let (mut client, mut server) = duplex(256);
        let raw_resp = b"HTTP/1.1 204 No Content\r\n\r\n";

        let srv = tokio::spawn(async move {
            let mut req = [0u8; 256];
            let _ = server.read(&mut req).await.unwrap();
            server.write_all(raw_resp).await.unwrap();
        });

        let mut buf = vec![0u8; 8192];
        let resp = send_and_read(&mut client, b"GET /empty HTTP/1.1\r\nHost: x\r\n\r\n", &mut buf, false)
            .await
            .unwrap();
        srv.await.unwrap();

        assert_eq!(resp.status, 204);
        assert_eq!(resp.headers_bytes, 0);
        assert_eq!(resp.body_bytes, 0);
        assert_eq!(resp.bytes_in, raw_resp.len());
    }

    #[tokio::test]
    async fn reads_eof_delimited_and_connection_close() {
        let (mut client, mut server) = duplex(1024);
        let raw_resp = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nbody-until-eof";

        let srv = tokio::spawn(async move {
            let mut req = [0u8; 256];
            let _ = server.read(&mut req).await.unwrap();
            server.write_all(raw_resp).await.unwrap();
            server.shutdown().await.unwrap();
        });

        let mut buf = vec![0u8; 8192];
        let resp = send_and_read(&mut client, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", &mut buf, false)
            .await
            .unwrap();
        srv.await.unwrap();

        assert_eq!(resp.status, 200);
        assert_eq!(resp.body_bytes, 14);
        assert_eq!(resp.bytes_in, raw_resp.len());
        assert!(resp.should_close);
    }

    #[tokio::test]
    async fn reads_large_content_length_without_growing_buffer() {
        let (mut client, mut server) = duplex(16384);
        let body_len = 100_000usize;
        let head = format!("HTTP/1.1 200 OK\r\nContent-Length: {body_len}\r\n\r\n");

        let srv = tokio::spawn(async move {
            let mut req = [0u8; 256];
            let _ = server.read(&mut req).await.unwrap();
            server.write_all(head.as_bytes()).await.unwrap();
            let chunk = vec![b'a'; 4096];
            let mut rem = body_len;
            while rem > 0 {
                let n = rem.min(chunk.len());
                server.write_all(&chunk[..n]).await.unwrap();
                rem -= n;
            }
        });

        let mut buf = vec![0u8; 8192];
        let resp = send_and_read(&mut client, b"GET /big HTTP/1.1\r\nHost: x\r\n\r\n", &mut buf, false)
            .await
            .unwrap();
        srv.await.unwrap();

        assert_eq!(resp.body_bytes, body_len);
        assert_eq!(buf.len(), 8192);
    }
}
