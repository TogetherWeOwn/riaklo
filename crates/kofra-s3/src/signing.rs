use crate::{Credentials, Error};
use aws_sigv4::{
    http_request::{
        sign, PayloadChecksumKind, PercentEncodingMode, SignableBody, SignableRequest,
        SignatureLocation, SigningSettings, UriPathNormalizationMode,
    },
    sign::v4,
};
use http::Request;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub(crate) fn now() -> Result<SystemTime, Error> {
    let elapsed = web_time::SystemTime::now()
        .duration_since(web_time::UNIX_EPOCH)
        .map_err(|_| Error::Signing)?;
    UNIX_EPOCH.checked_add(elapsed).ok_or(Error::Signing)
}

pub(crate) fn sign_request(
    request: &mut Request<Vec<u8>>,
    credentials: &Credentials,
    region: &str,
    time: SystemTime,
    expires: Option<Duration>,
) -> Result<(), Error> {
    let mut settings = SigningSettings::default();
    settings.percent_encoding_mode = PercentEncodingMode::Single;
    settings.uri_path_normalization_mode = UriPathNormalizationMode::Disabled;
    let payload = if let Some(expires) = expires {
        settings.signature_location = SignatureLocation::QueryParams;
        settings.expires_in = Some(expires);
        SignableBody::UnsignedPayload
    } else {
        settings.payload_checksum_kind = PayloadChecksumKind::XAmzSha256;
        SignableBody::Bytes(request.body())
    };

    let params = v4::SigningParams::builder()
        .identity(&credentials.0)
        .region(region)
        .name("s3")
        .time(time)
        .settings(settings)
        .build()
        .map_err(|_| Error::Signing)?
        .into();
    let headers = request
        .headers()
        .iter()
        .map(|(name, value)| Ok((name.as_str(), value.to_str().map_err(|_| Error::Signing)?)))
        .collect::<Result<Vec<_>, _>>()?;
    let signable = SignableRequest::new(
        request.method().as_str(),
        request.uri().to_string(),
        headers.into_iter(),
        payload,
    )
    .map_err(|_| Error::Signing)?;
    // The signer traces request paths, query parameters, and optionally payloads.
    let (instructions, _) =
        tracing::subscriber::with_default(tracing::subscriber::NoSubscriber::default(), || {
            sign(signable, &params)
        })
        .map_err(|_| Error::Signing)?
        .into_parts();
    instructions.apply_to_request_http1x(request);
    if let Some(authorization) = request.headers_mut().get_mut(http::header::AUTHORIZATION) {
        authorization.set_sensitive(true);
    }
    Ok(())
}
