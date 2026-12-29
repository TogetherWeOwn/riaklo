//! Path-style Kofra S3 client for Workers and other HTTP transports.
//!
//! Pass the tenant's HTTPS endpoint, signing region, and credentials from Worker
//! secrets to [`Client::new`]. Keep presigned URLs private until sharing them
//! with the intended recipient. Object bodies are buffered. Use multipart for
//! uploads larger than a single request can hold, and presigned GET for large reads.

mod signing;
#[cfg(all(target_arch = "wasm32", feature = "workers"))]
mod worker_transport;
mod xml;

#[cfg(all(target_arch = "wasm32", feature = "workers"))]
pub use worker_transport::WorkersTransport;

use aws_smithy_runtime_api::client::identity::Identity;
use http::{header, HeaderMap, Method, Request, Response, StatusCode};
use percent_encoding::{utf8_percent_encode, AsciiSet, NON_ALPHANUMERIC};
use serde::{Deserialize, Serialize};
use std::{fmt, future::Future, time::Duration};
use url::Url;

const QUERY_ENCODING: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'-')
    .remove(b'_')
    .remove(b'.')
    .remove(b'~');
const KEY_ENCODING: &AsciiSet = &QUERY_ENCODING.remove(b'/');
const NO_STORE: header::HeaderValue = header::HeaderValue::from_static("no-store");

#[derive(Clone)]
pub struct Credentials(Identity);

impl Credentials {
    pub fn new(access_key_id: &str, secret_access_key: &str) -> Result<Self, Error> {
        if access_key_id.is_empty()
            || !access_key_id
                .bytes()
                .all(|byte| byte.is_ascii_graphic() && !matches!(byte, b',' | b'/'))
            || secret_access_key.is_empty()
        {
            return Err(Error::InvalidInput("credentials"));
        }
        Ok(Self(
            aws_credential_types::Credentials::new(
                access_key_id,
                secret_access_key,
                None,
                None,
                "tenant",
            )
            .into(),
        ))
    }
}

/// Sends a signed request as supplied, without following redirects.
pub trait Transport {
    fn send(
        &self,
        request: Request<Vec<u8>>,
    ) -> impl Future<Output = Result<Response<Vec<u8>>, TransportError>>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TransportError;

#[derive(Debug)]
pub enum Error {
    InvalidInput(&'static str),
    Signing,
    Transport,
    InvalidResponse(&'static str),
    /// An S3 error can also arrive in a successful HTTP response during completion.
    Service {
        status: StatusCode,
        code: Option<String>,
        request_id: Option<String>,
    },
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidInput(field) => write!(formatter, "invalid S3 {field}"),
            Self::Signing => formatter.write_str("S3 signing failed"),
            Self::Transport => formatter.write_str("S3 transport failed"),
            Self::InvalidResponse(field) => write!(formatter, "invalid S3 response {field}"),
            Self::Service {
                status, request_id, ..
            } => {
                write!(formatter, "S3 request failed (HTTP {}", status.as_u16())?;
                if let Some(request_id) = request_id {
                    write!(formatter, ", request id {request_id}")?;
                }
                formatter.write_str(")")
            }
        }
    }
}

impl std::error::Error for Error {}

pub type ObjectMetadata = HeaderMap;

pub struct Object {
    pub metadata: ObjectMetadata,
    pub body: Vec<u8>,
}

#[derive(Clone, Copy, Default)]
pub struct ListOptions<'a> {
    pub prefix: Option<&'a str>,
    pub delimiter: Option<&'a str>,
    /// Pass the previous page's token back verbatim.
    pub continuation_token: Option<&'a str>,
    pub max_keys: Option<u16>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct ListPage {
    pub objects: Vec<ListedObject>,
    pub common_prefixes: Vec<String>,
    pub next_continuation_token: Option<String>,
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "PascalCase")]
pub struct ListedObject {
    pub key: String,
    pub size: u64,
    #[serde(rename = "ETag")]
    pub etag: String,
    pub last_modified: String,
}

#[derive(Debug, PartialEq, Eq)]
pub struct MultipartPage {
    pub uploads: Vec<ListedUpload>,
    pub next: Option<MultipartMarker>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct MultipartMarker {
    pub key: String,
    pub upload_id: String,
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "PascalCase")]
pub struct ListedUpload {
    pub key: String,
    pub upload_id: String,
    pub initiated: String,
}

/// An uploaded part's ETag must be preserved verbatim for completion.
#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "PascalCase")]
pub struct CompletedPart {
    pub part_number: u16,
    #[serde(rename = "ETag")]
    pub etag: String,
}

#[derive(Clone)]
pub struct Client<T> {
    origin: String,
    region: String,
    credentials: Credentials,
    transport: T,
}

impl<T: Transport> Client<T> {
    /// The endpoint must be an HTTPS origin. The bucket belongs in each operation.
    pub fn new(
        endpoint: &str,
        region: &str,
        credentials: Credentials,
        transport: T,
    ) -> Result<Self, Error> {
        let endpoint = Url::parse(endpoint).map_err(|_| Error::InvalidInput("endpoint"))?;
        if endpoint.scheme() != "https"
            || endpoint.host().is_none()
            || endpoint.path() != "/"
            || !endpoint.username().is_empty()
            || endpoint.password().is_some()
            || endpoint.query().is_some()
            || endpoint.fragment().is_some()
        {
            return Err(Error::InvalidInput("endpoint"));
        }
        if region.is_empty()
            || !region
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
        {
            return Err(Error::InvalidInput("region"));
        }
        Ok(Self {
            origin: endpoint.origin().ascii_serialization(),
            region: region.into(),
            credentials,
            transport,
        })
    }

    pub async fn put(
        &self,
        bucket: &str,
        key: &str,
        body: Vec<u8>,
        content_type: Option<&str>,
    ) -> Result<ObjectMetadata, Error> {
        let request = self.request(Method::PUT, bucket, Some(key), &[], body, content_type)?;
        Ok(self.send(request).await?.into_parts().0.headers)
    }

    pub async fn get(&self, bucket: &str, key: &str) -> Result<Object, Error> {
        let request = self.request(Method::GET, bucket, Some(key), &[], vec![], None)?;
        let (parts, body) = self.send(request).await?.into_parts();
        Ok(Object {
            metadata: parts.headers,
            body,
        })
    }

    pub async fn head(&self, bucket: &str, key: &str) -> Result<ObjectMetadata, Error> {
        let request = self.request(Method::HEAD, bucket, Some(key), &[], vec![], None)?;
        Ok(self.send(request).await?.into_parts().0.headers)
    }

    pub async fn delete(&self, bucket: &str, key: &str) -> Result<(), Error> {
        let request = self.request(Method::DELETE, bucket, Some(key), &[], vec![], None)?;
        self.send(request).await?;
        Ok(())
    }

    pub async fn list(&self, bucket: &str, options: ListOptions<'_>) -> Result<ListPage, Error> {
        if options.max_keys.is_some_and(|max| max > 1000) {
            return Err(Error::InvalidInput("max keys"));
        }
        let max_keys = options.max_keys.map(|max| max.to_string());
        let mut query = vec![("list-type", "2"), ("encoding-type", "url")];
        query.extend(
            [
                ("prefix", options.prefix),
                ("delimiter", options.delimiter),
                ("continuation-token", options.continuation_token),
                ("max-keys", max_keys.as_deref()),
            ]
            .into_iter()
            .filter_map(|(name, value)| value.map(|value| (name, value))),
        );
        let request = self.request(Method::GET, bucket, None, &query, vec![], None)?;
        match xml::parse(&self.send(request).await?)? {
            xml::Output::ListBucketResult(list) => list.into_page(),
            _ => Err(Error::InvalidResponse("list result")),
        }
    }

    /// Lists incomplete uploads under a prefix, including uploads whose ID was lost.
    pub async fn list_multipart(
        &self,
        bucket: &str,
        prefix: &str,
        marker: Option<&MultipartMarker>,
        max_uploads: u16,
    ) -> Result<MultipartPage, Error> {
        if prefix.is_empty() || !(1..=1000).contains(&max_uploads) {
            return Err(Error::InvalidInput("multipart listing scope or size"));
        }
        let count = max_uploads.to_string();
        let mut query = vec![
            ("uploads", ""),
            ("prefix", prefix),
            ("max-uploads", count.as_str()),
        ];
        if let Some(marker) = marker {
            query.extend([
                ("key-marker", marker.key.as_str()),
                ("upload-id-marker", marker.upload_id.as_str()),
            ]);
        }
        let request = self.request(Method::GET, bucket, None, &query, vec![], None)?;
        match xml::parse(&self.send(request).await?)? {
            xml::Output::ListMultipartUploadsResult(page) => page.into_page(prefix),
            _ => Err(Error::InvalidResponse("multipart list result")),
        }
    }

    pub async fn initiate_multipart(
        &self,
        bucket: &str,
        key: &str,
        content_type: Option<&str>,
    ) -> Result<String, Error> {
        let request = self.request(
            Method::POST,
            bucket,
            Some(key),
            &[("uploads", "")],
            vec![],
            content_type,
        )?;
        match xml::parse(&self.send(request).await?)? {
            xml::Output::InitiateMultipartUploadResult { upload_id } if !upload_id.is_empty() => {
                Ok(upload_id)
            }
            _ => Err(Error::InvalidResponse("upload ID")),
        }
    }

    /// Uploads or replaces one part. S3 requires every part except the last to be
    /// at least 5 MiB. A failed operation leaves the upload available to retry or abort.
    pub async fn upload_part(
        &self,
        bucket: &str,
        key: &str,
        upload_id: &str,
        part_number: u16,
        body: Vec<u8>,
    ) -> Result<CompletedPart, Error> {
        if !(1..=10_000).contains(&part_number) {
            return Err(Error::InvalidInput("part number"));
        }
        let request = self.request(
            Method::PUT,
            bucket,
            Some(key),
            &[
                ("partNumber", &part_number.to_string()),
                ("uploadId", upload_id),
            ],
            body,
            None,
        )?;
        let response = self.send(request).await?;
        let etag = response
            .headers()
            .get(header::ETAG)
            .and_then(|value| value.to_str().ok())
            .filter(|value| !value.is_empty())
            .ok_or(Error::InvalidResponse("part ETag"))?;
        Ok(CompletedPart {
            part_number,
            etag: etag.into(),
        })
    }

    /// Completes an upload using ETags in strictly ascending part-number order.
    /// Returns the completed object's ETag.
    pub async fn complete_multipart(
        &self,
        bucket: &str,
        key: &str,
        upload_id: &str,
        parts: &[CompletedPart],
    ) -> Result<String, Error> {
        let body = xml::complete_body(parts)?;
        let request = self.request(
            Method::POST,
            bucket,
            Some(key),
            &[("uploadId", upload_id)],
            body,
            Some("application/xml"),
        )?;
        match xml::parse(&self.send(request).await?)? {
            xml::Output::CompleteMultipartUploadResult { etag } if !etag.is_empty() => Ok(etag),
            _ => Err(Error::InvalidResponse("completed object ETag")),
        }
    }

    /// Cancels an unfinished upload. Wait for in-flight part uploads before aborting.
    pub async fn abort_multipart(
        &self,
        bucket: &str,
        key: &str,
        upload_id: &str,
    ) -> Result<(), Error> {
        let request = self.request(
            Method::DELETE,
            bucket,
            Some(key),
            &[("uploadId", upload_id)],
            vec![],
            None,
        )?;
        self.send(request).await?;
        Ok(())
    }

    /// Signs a GET URL valid for 1 to 604,800 whole seconds.
    pub fn presign_get(&self, bucket: &str, key: &str, expires: Duration) -> Result<Url, Error> {
        self.presign_get_at(bucket, key, expires, signing::now()?, None)
    }

    /// Like [`Self::presign_get`], but the caller must send `Cache-Control: no-store`.
    pub fn presign_get_no_store(
        &self,
        bucket: &str,
        key: &str,
        expires: Duration,
    ) -> Result<Url, Error> {
        self.presign_get_at(bucket, key, expires, signing::now()?, Some(NO_STORE))
    }

    fn presign_get_at(
        &self,
        bucket: &str,
        key: &str,
        expires: Duration,
        time: std::time::SystemTime,
        cache_control: Option<header::HeaderValue>,
    ) -> Result<Url, Error> {
        if !(1..=604_800).contains(&expires.as_secs()) || expires.subsec_nanos() != 0 {
            return Err(Error::InvalidInput("presigned URL expiry"));
        }
        let mut request = self.request(Method::GET, bucket, Some(key), &[], vec![], None)?;
        if let Some(value) = cache_control {
            request.headers_mut().insert(header::CACHE_CONTROL, value);
        }
        signing::sign_request(
            &mut request,
            &self.credentials,
            &self.region,
            time,
            Some(expires),
        )?;
        Url::parse(&request.uri().to_string()).map_err(|_| Error::Signing)
    }

    async fn send(&self, mut request: Request<Vec<u8>>) -> Result<Response<Vec<u8>>, Error> {
        // Otherwise Workers adds an unsigned Cache-Control header for no-store fetches.
        request
            .headers_mut()
            .insert(header::CACHE_CONTROL, NO_STORE);
        signing::sign_request(
            &mut request,
            &self.credentials,
            &self.region,
            signing::now()?,
            None,
        )?;
        let response = self
            .transport
            .send(request)
            .await
            .map_err(|_| Error::Transport)?;
        if !response.status().is_success() {
            return Err(xml::service_error(&response));
        }
        Ok(response)
    }

    fn request(
        &self,
        method: Method,
        bucket: &str,
        key: Option<&str>,
        query: &[(&str, &str)],
        body: Vec<u8>,
        content_type: Option<&str>,
    ) -> Result<Request<Vec<u8>>, Error> {
        let bucket_edge = |byte: u8| byte.is_ascii_lowercase() || byte.is_ascii_digit();
        if !(3..=63).contains(&bucket.len())
            || !bucket_edge(bucket.as_bytes()[0])
            || !bucket_edge(bucket.as_bytes()[bucket.len() - 1])
            || !bucket
                .bytes()
                .all(|byte| bucket_edge(byte) || matches!(byte, b'-' | b'.'))
            || bucket.contains("..")
        {
            return Err(Error::InvalidInput("bucket"));
        }
        let mut uri = format!("{}/{bucket}", self.origin);
        if let Some(key) = key {
            // Fetch normalizes dot segments, which could target a different object.
            if key.is_empty()
                || key.len() > 1024
                || key.split('/').any(|part| matches!(part, "." | ".."))
            {
                return Err(Error::InvalidInput("object key"));
            }
            uri.push('/');
            uri.extend(utf8_percent_encode(key, KEY_ENCODING));
        }
        let mut separator = '?';
        for &(name, value) in query {
            if name == "uploadId" && value.is_empty() {
                return Err(Error::InvalidInput("upload ID"));
            }
            uri.push(separator);
            uri.push_str(name);
            uri.push('=');
            uri.extend(utf8_percent_encode(value, QUERY_ENCODING));
            separator = '&';
        }
        let mut request = Request::builder().method(method).uri(uri);
        if let Some(content_type) = content_type {
            request = request.header(header::CONTENT_TYPE, content_type);
        }
        request
            .body(body)
            .map_err(|_| Error::InvalidInput("request"))
    }
}

#[cfg(test)]
mod tests;
