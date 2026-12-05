use chrono::DateTime;
use kofra_s3::{Client, Credentials, Error as S3Error, WorkersTransport};
use worker::{console_error, console_log, Env};

const MAX_AGE_SECONDS: i64 = 36 * 60 * 60;
const PAGE_SIZE: u16 = 100;
const MAX_PAGES: usize = 100;
const MAX_ABORTS_PER_TICK: usize = 200;

pub async fn run(env: &Env, scheduled_at: i64) -> Result<(), &'static str> {
    let get = |name| env.var(name).map(|v| v.to_string()).map_err(|_| "config");
    let prefix = get("MULTIPART_RETENTION_PREFIX")?;
    if !prefix.strip_suffix('/').is_some_and(|path| {
        path.split('/').all(|segment| {
            !segment.is_empty()
                && segment
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        })
    }) {
        return Err("prefix");
    }
    let bucket = get("MULTIPART_RETENTION_BUCKET")?;
    let secret = |name| {
        env.secret(name)
            .map(|v| v.to_string())
            .map_err(|_| "credentials")
    };
    let credentials = Credentials::new(
        &secret("MULTIPART_RETENTION_ACCESS_KEY_ID")?,
        &secret("MULTIPART_RETENTION_SECRET_ACCESS_KEY")?,
    )
    .map_err(|_| "credentials")?;
    let client = Client::new(
        &get("MULTIPART_RETENTION_ENDPOINT")?,
        &get("MULTIPART_RETENTION_REGION")?,
        credentials,
        WorkersTransport,
    )
    .map_err(|_| "config")?;

    let cutoff = scheduled_at - MAX_AGE_SECONDS;
    let mut marker = None;
    let mut aborted = 0;
    let mut failures = 0;
    let mut remaining_aborts = MAX_ABORTS_PER_TICK;
    let mut completed = false;
    'pages: for _ in 0..MAX_PAGES {
        let page = client
            .list_multipart(&bucket, &prefix, marker.as_ref(), PAGE_SIZE)
            .await
            .map_err(|_| "list")?;
        if page.next.is_some() && page.next == marker {
            return Err("pagination");
        }
        for upload in page.uploads {
            let Ok(initiated) = DateTime::parse_from_rfc3339(&upload.initiated) else {
                failures += 1;
                continue;
            };
            // Round neither side of the age boundary when Kofra includes fractions.
            if initiated.timestamp() > cutoff
                || (initiated.timestamp() == cutoff && initiated.timestamp_subsec_nanos() > 0)
            {
                continue;
            }
            if remaining_aborts == 0 {
                break 'pages;
            }
            remaining_aborts -= 1;
            match client
                .abort_multipart(&bucket, &upload.key, &upload.upload_id)
                .await
            {
                Ok(()) => aborted += 1,
                Err(S3Error::Service {
                    status,
                    code: Some(code),
                    ..
                }) if status.as_u16() == 404 && code == "NoSuchUpload" => {}
                Err(_) => failures += 1,
            }
        }
        marker = page.next;
        if marker.is_none() {
            completed = true;
            break;
        }
    }
    if failures != 0 {
        console_error!("multipart_retention | aborted={aborted} failures={failures}");
        return Err("abort or initiation time");
    }
    if !completed && remaining_aborts != 0 {
        return Err("page limit");
    }
    console_log!(
        "multipart_retention | aborted={aborted} deferred={}",
        !completed
    );
    Ok(())
}
