use crate::{
    CompletedPart, Error, ListPage, ListedObject, ListedUpload, MultipartMarker, MultipartPage,
};
use http::Response;
use percent_encoding::percent_decode_str;
use serde::{Deserialize, Serialize};

#[derive(Deserialize)]
pub(crate) enum Output {
    Error(ServiceError),
    ListBucketResult(ListOutput),
    ListMultipartUploadsResult(MultipartOutput),
    InitiateMultipartUploadResult {
        #[serde(rename = "UploadId")]
        upload_id: String,
    },
    CompleteMultipartUploadResult {
        #[serde(rename = "ETag")]
        etag: String,
    },
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
pub(crate) struct ServiceError {
    code: Option<String>,
    request_id: Option<String>,
}

impl ServiceError {
    fn into_error(self, response: &Response<Vec<u8>>) -> Error {
        response_error(response, self.code, self.request_id)
    }
}

pub(crate) fn service_error(response: &Response<Vec<u8>>) -> Error {
    match quick_xml::de::from_reader(response.body().as_slice()) {
        Ok(Output::Error(error)) => error.into_error(response),
        _ => response_error(response, None, None),
    }
}

fn response_error(
    response: &Response<Vec<u8>>,
    code: Option<String>,
    request_id: Option<String>,
) -> Error {
    let request_id = response
        .headers()
        .get("x-amz-request-id")
        .and_then(|header| header.to_str().ok())
        .map(str::to_owned)
        .or(request_id)
        .filter(|id| !id.is_empty() && id.len() <= 256 && id.bytes().all(|b| b.is_ascii_graphic()));
    Error::Service {
        status: response.status(),
        code,
        request_id,
    }
}

pub(crate) fn parse(response: &Response<Vec<u8>>) -> Result<Output, Error> {
    match quick_xml::de::from_reader(response.body().as_slice()) {
        Ok(Output::Error(error)) => Err(error.into_error(response)),
        Ok(output) => Ok(output),
        Err(_) => Err(Error::InvalidResponse("XML")),
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
pub(crate) struct ListOutput {
    encoding_type: Option<String>,
    is_truncated: bool,
    next_continuation_token: Option<String>,
    #[serde(default)]
    contents: Vec<ListedObject>,
    #[serde(default)]
    common_prefixes: Vec<CommonPrefix>,
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
struct CommonPrefix {
    prefix: String,
}

impl ListOutput {
    pub(crate) fn into_page(self) -> Result<ListPage, Error> {
        let next_continuation_token = if self.is_truncated {
            Some(
                self.next_continuation_token
                    .filter(|token| !token.is_empty())
                    .ok_or(Error::InvalidResponse("continuation token"))?,
            )
        } else {
            None
        };
        let mut objects = self.contents;
        let mut common_prefixes: Vec<_> =
            self.common_prefixes.into_iter().map(|p| p.prefix).collect();
        if self.encoding_type.as_deref() == Some("url") {
            for value in objects
                .iter_mut()
                .map(|object| &mut object.key)
                .chain(&mut common_prefixes)
            {
                // Decode form-style spaces before percent escapes so %2B stays a plus.
                let encoded = value.replace('+', " ");
                *value = percent_decode_str(&encoded)
                    .decode_utf8()
                    .map_err(|_| Error::InvalidResponse("URL-encoded key or prefix"))?
                    .into_owned();
            }
        }
        Ok(ListPage {
            objects,
            common_prefixes,
            next_continuation_token,
        })
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "PascalCase")]
pub(crate) struct MultipartOutput {
    is_truncated: bool,
    next_key_marker: Option<String>,
    next_upload_id_marker: Option<String>,
    #[serde(rename = "Upload", default)]
    uploads: Vec<ListedUpload>,
}

impl MultipartOutput {
    pub(crate) fn into_page(self, prefix: &str) -> Result<MultipartPage, Error> {
        if self.uploads.iter().any(|upload| {
            !upload.key.starts_with(prefix) || upload.key == prefix || upload.upload_id.is_empty()
        }) {
            return Err(Error::InvalidResponse(
                "multipart upload outside requested scope or missing ID",
            ));
        }
        let next = if self.is_truncated {
            match (self.next_key_marker, self.next_upload_id_marker) {
                (Some(key), Some(upload_id))
                    if key.starts_with(prefix) && !upload_id.is_empty() =>
                {
                    Some(MultipartMarker { key, upload_id })
                }
                _ => return Err(Error::InvalidResponse("multipart listing markers")),
            }
        } else {
            None
        };
        Ok(MultipartPage {
            uploads: self.uploads,
            next,
        })
    }
}

pub(crate) fn complete_body(parts: &[CompletedPart]) -> Result<Vec<u8>, Error> {
    if parts.is_empty()
        || parts
            .iter()
            .any(|part| !(1..=10_000).contains(&part.part_number) || part.etag.is_empty())
        || parts
            .windows(2)
            .any(|pair| pair[0].part_number >= pair[1].part_number)
    {
        return Err(Error::InvalidInput("multipart completion parts"));
    }
    #[derive(Serialize)]
    struct CompleteMultipartUpload<'a> {
        #[serde(rename = "Part")]
        parts: &'a [CompletedPart],
    }
    quick_xml::se::to_string(&CompleteMultipartUpload { parts })
        .map(String::into_bytes)
        .map_err(|_| Error::InvalidInput("multipart completion XML"))
}
