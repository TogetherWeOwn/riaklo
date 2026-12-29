use super::*;
use futures_executor::block_on;
use std::{cell::RefCell, collections::VecDeque, time::UNIX_EPOCH};

struct Exchange {
    method: Method,
    path: &'static str,
    response: Response<Vec<u8>>,
}

#[derive(Default)]
struct Mock {
    pending: RefCell<VecDeque<Exchange>>,
    sent: RefCell<Vec<Request<Vec<u8>>>>,
}

impl Transport for Mock {
    async fn send(&self, request: Request<Vec<u8>>) -> Result<Response<Vec<u8>>, TransportError> {
        let expected = self
            .pending
            .borrow_mut()
            .pop_front()
            .expect("unexpected request");
        assert_eq!(request.method(), expected.method);
        assert_eq!(request.uri().path_and_query().unwrap(), expected.path);
        assert!(request.headers()[header::AUTHORIZATION].is_sensitive());
        assert_eq!(request.headers()[header::CACHE_CONTROL], "no-store");
        assert!(request.headers()[header::AUTHORIZATION]
            .to_str()
            .unwrap()
            .contains("/us-east-1/s3/aws4_request, SignedHeaders=cache-control;"));
        assert_eq!(request.headers()["x-amz-date"].as_bytes().len(), 16);
        assert_eq!(
            request.headers()["x-amz-content-sha256"].as_bytes().len(),
            64
        );
        self.sent.borrow_mut().push(request);
        Ok(expected.response)
    }
}

fn credentials() -> Credentials {
    // Public S3 SigV4 worked-example credentials from the AWS documentation.
    Credentials::new(
        "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    )
    .unwrap()
}

fn client(exchanges: impl IntoIterator<Item = Exchange>) -> Client<Mock> {
    Client::new(
        "https://objects.example:9443/",
        "us-east-1",
        credentials(),
        Mock {
            pending: RefCell::new(exchanges.into_iter().collect()),
            ..Mock::default()
        },
    )
    .unwrap()
}

fn exchange(method: Method, path: &'static str, status: u16, body: &str) -> Exchange {
    Exchange {
        method,
        path,
        response: Response::builder()
            .status(status)
            .body(body.as_bytes().to_vec())
            .unwrap(),
    }
}

const BUCKET: &str = "member-files";
const KEY: &str = "dir//a +%?#/é";
const PATH: &str = "/member-files/dir//a%20%2B%25%3F%23/%C3%A9";

#[test]
fn signs_aws_s3_header_example() {
    let mut request = Request::get("https://examplebucket.s3.amazonaws.com/test.txt")
        .header(header::RANGE, "bytes=0-9")
        .body(vec![])
        .unwrap();
    signing::sign_request(
        &mut request,
        &credentials(),
        "us-east-1",
        UNIX_EPOCH + Duration::from_secs(1_369_353_600),
        None,
    )
    .unwrap();
    assert_eq!(
        request.headers()[header::AUTHORIZATION],
        concat!(
            "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, ",
            "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, ",
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
        )
    );
}

#[test]
fn presigns_encoded_path_and_port_without_sending_a_request() {
    let client = client([]);
    let url = client
        .presign_get_at(
            BUCKET,
            KEY,
            Duration::from_secs(86_400),
            UNIX_EPOCH + Duration::from_secs(1_369_353_600),
            None,
        )
        .unwrap();
    assert_eq!(url.path(), PATH);
    let query: std::collections::BTreeMap<_, _> = url.query_pairs().collect();
    assert_eq!(query["X-Amz-Date"], "20130524T000000Z");
    assert_eq!(query["X-Amz-Expires"], "86400");
    assert_eq!(query["X-Amz-SignedHeaders"], "host");
    assert_eq!(
        query["X-Amz-Signature"],
        "2db142743afd0f93232dee5c997120cb17ebfa8eda67089ad28487b08ce5f7d6"
    );
    assert_eq!(url.port(), Some(9443));
    assert!(client
        .presign_get(BUCKET, KEY, Duration::from_secs(1))
        .is_ok());
    let download = client
        .presign_get_no_store(BUCKET, KEY, Duration::from_secs(1))
        .unwrap();
    let query: std::collections::BTreeMap<_, _> = download.query_pairs().collect();
    assert_eq!(query["X-Amz-SignedHeaders"], "cache-control;host");
    for expiry in [
        Duration::ZERO,
        Duration::from_millis(1500),
        Duration::from_secs(604_801),
    ] {
        assert!(matches!(
            client.presign_get(BUCKET, KEY, expiry),
            Err(Error::InvalidInput(_))
        ));
    }
}

#[test]
fn puts_gets_heads_and_deletes_the_same_key() {
    let mut head = exchange(Method::HEAD, PATH, 200, "");
    head.response
        .headers_mut()
        .insert(header::CONTENT_LENGTH, "5".parse().unwrap());
    let mut put = exchange(Method::PUT, PATH, 200, "");
    put.response
        .headers_mut()
        .insert(header::ETAG, "\"abc\"".parse().unwrap());
    let client = client([
        put,
        exchange(Method::GET, PATH, 200, "hello"),
        head,
        exchange(Method::DELETE, PATH, 204, ""),
    ]);

    block_on(async {
        let result = client
            .put(BUCKET, KEY, b"hello".to_vec(), Some("text/plain"))
            .await
            .unwrap();
        assert_eq!(result[header::ETAG], "\"abc\"");
        assert_eq!(client.get(BUCKET, KEY).await.unwrap().body, b"hello");
        assert_eq!(
            client.head(BUCKET, KEY).await.unwrap()[header::CONTENT_LENGTH],
            "5"
        );
        client.delete(BUCKET, KEY).await.unwrap();
    });
    let sent = client.transport.sent.borrow();
    assert_eq!(sent[0].body(), b"hello");
    assert_eq!(sent[0].headers()[header::CONTENT_TYPE], "text/plain");
    assert_eq!(
        sent[0].headers()["x-amz-content-sha256"],
        "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    );
    assert!(sent[1..].iter().all(|request| request.body().is_empty()));
}

#[test]
fn lists_pages_and_preserves_opaque_token() {
    let client = client([
        exchange(
            Method::GET,
            "/member-files?list-type=2&encoding-type=url&prefix=dir%2F&delimiter=%2F&max-keys=2",
            200,
            r#"<?xml version="1.0"?>
            <ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
              <EncodingType>url</EncodingType><IsTruncated>true</IsTruncated>
              <Contents><Key>dir%2Fmy+file%2B%25</Key><LastModified>2026-12-04T00:00:00Z</LastModified>
                <ETag>&quot;example&quot;</ETag><Size>4294967296</Size></Contents>
              <CommonPrefixes><Prefix>dir%2Fother+files%20here%2B%2F</Prefix></CommonPrefixes>
              <NextContinuationToken>a+/=&amp;%20</NextContinuationToken>
            </ListBucketResult>"#,
        ),
        exchange(
            Method::GET,
            "/member-files?list-type=2&encoding-type=url&prefix=dir%2F&delimiter=%2F&continuation-token=a%2B%2F%3D%26%2520&max-keys=2",
            200,
            "<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>",
        ),
    ]);
    block_on(async {
        let mut options = ListOptions {
            prefix: Some("dir/"),
            delimiter: Some("/"),
            max_keys: Some(2),
            ..ListOptions::default()
        };
        let page = client.list(BUCKET, options).await.unwrap();
        assert_eq!(page.objects[0].key, "dir/my file+%");
        assert_eq!(page.objects[0].size, 4_294_967_296);
        assert_eq!(page.objects[0].etag, "\"example\"");
        assert_eq!(page.common_prefixes, ["dir/other files here+/"]);
        options.continuation_token = page.next_continuation_token.as_deref();
        let page = client.list(BUCKET, options).await.unwrap();
        assert!(page.objects.is_empty());
        assert_eq!(page.next_continuation_token, None);
    });
}

#[test]
fn completes_multipart_with_escaped_etags_and_can_abort() {
    let mut upload = exchange(
        Method::PUT,
        "/member-files/blob?partNumber=10&uploadId=id%2B%2F%3D",
        200,
        "",
    );
    upload
        .response
        .headers_mut()
        .insert(header::ETAG, "\"a&<b>\"".parse().unwrap());
    let client = client([
        exchange(
            Method::POST,
            "/member-files/blob?uploads=",
            200,
            "<InitiateMultipartUploadResult><UploadId>id+/=</UploadId></InitiateMultipartUploadResult>",
        ),
        upload,
        exchange(
            Method::POST,
            "/member-files/blob?uploadId=id%2B%2F%3D",
            200,
            " \n <CompleteMultipartUploadResult><ETag>&quot;complete&quot;</ETag></CompleteMultipartUploadResult>",
        ),
        exchange(Method::DELETE, "/member-files/blob?uploadId=abandoned", 204, ""),
    ]);
    block_on(async {
        let id = client
            .initiate_multipart(BUCKET, "blob", Some("application/octet-stream"))
            .await
            .unwrap();
        assert_eq!(id, "id+/=");
        let part = client
            .upload_part(BUCKET, "blob", &id, 10, vec![1, 2, 3])
            .await
            .unwrap();
        assert_eq!(part.part_number, 10);
        assert_eq!(
            client
                .complete_multipart(BUCKET, "blob", &id, &[part])
                .await
                .unwrap(),
            "\"complete\""
        );
        client
            .abort_multipart(BUCKET, "blob", "abandoned")
            .await
            .unwrap();
    });
    let sent = client.transport.sent.borrow();
    assert_eq!(
        sent[0].headers()[header::CONTENT_TYPE],
        "application/octet-stream"
    );
    assert_eq!(sent[1].body(), &[1, 2, 3]);
    assert_eq!(sent[2].headers()[header::CONTENT_TYPE], "application/xml");
    assert_eq!(
        std::str::from_utf8(sent[2].body()).unwrap(),
        "<CompleteMultipartUpload><Part><PartNumber>10</PartNumber><ETag>\"a&amp;&lt;b&gt;\"</ETag></Part></CompleteMultipartUpload>"
    );
}

#[test]
fn surfaces_http_errors_and_embedded_completion_errors() {
    let mut head = exchange(Method::HEAD, "/member-files/missing", 404, "");
    head.response
        .headers_mut()
        .insert("x-amz-request-id", "missing-ref".parse().unwrap());
    let client = client([
        head,
        exchange(
            Method::POST,
            "/member-files/blob?uploadId=failed",
            200,
            " \n <Error><Code>InvalidPart</Code><Message>private data</Message><RequestId>failed-ref</RequestId></Error>",
        ),
        exchange(
            Method::GET,
            "/member-files?list-type=2&encoding-type=url",
            200,
            "<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>",
        ),
    ]);
    block_on(async {
        let head_error = client.head(BUCKET, "missing").await.unwrap_err();
        assert!(matches!(
            head_error,
            Error::Service { status: StatusCode::NOT_FOUND, request_id: Some(id), .. }
            if id == "missing-ref"
        ));
        let parts = [CompletedPart {
            part_number: 1,
            etag: "etag".into(),
        }];
        let completion_error = client
            .complete_multipart(BUCKET, "blob", "failed", &parts)
            .await
            .unwrap_err();
        assert!(!completion_error.to_string().contains("private data"));
        assert!(matches!(
            completion_error,
            Error::Service { status: StatusCode::OK, code: Some(code), request_id: Some(id) }
            if code == "InvalidPart" && id == "failed-ref"
        ));
        assert!(matches!(
            client.list(BUCKET, ListOptions::default()).await,
            Err(Error::InvalidResponse("continuation token"))
        ));
    });
}

#[test]
fn rejects_unsafe_paths_and_invalid_multipart_inputs_before_fetch() {
    let client = client([]);
    assert!(Client::new(
        "http://objects.example",
        "region",
        credentials(),
        Mock::default()
    )
    .is_err());
    assert!(Client::new(
        "https://user@objects.example",
        "region",
        credentials(),
        Mock::default()
    )
    .is_err());
    block_on(async {
        assert!(matches!(
            client.delete("..", "file").await,
            Err(Error::InvalidInput("bucket"))
        ));
        for key in ["", "one/../two", "one/./two"] {
            assert!(matches!(
                client.delete(BUCKET, key).await,
                Err(Error::InvalidInput("object key"))
            ));
        }
        assert!(matches!(
            client.upload_part(BUCKET, "blob", "id", 0, vec![]).await,
            Err(Error::InvalidInput("part number"))
        ));
        assert!(matches!(
            client.abort_multipart(BUCKET, "blob", "").await,
            Err(Error::InvalidInput("upload ID"))
        ));
        let parts = [
            CompletedPart {
                part_number: 2,
                etag: "first".into(),
            },
            CompletedPart {
                part_number: 1,
                etag: "second".into(),
            },
        ];
        assert!(matches!(
            client
                .complete_multipart(BUCKET, "blob", "id", &parts)
                .await,
            Err(Error::InvalidInput(_))
        ));
    });
}

#[test]
fn lists_incomplete_uploads_and_passes_both_markers() {
    let client = client([
        exchange(
            Method::GET,
            "/member-files?uploads=&prefix=lane%2F&max-uploads=1",
            200,
            "<ListMultipartUploadsResult><IsTruncated>true</IsTruncated>             <NextKeyMarker>lane/my +file</NextKeyMarker><NextUploadIdMarker>x+/=</NextUploadIdMarker>             <Upload><Key>lane/my +file</Key><UploadId>x+/=</UploadId>             <Initiated>2026-12-03T08:30:45.123Z</Initiated></Upload></ListMultipartUploadsResult>",
        ),
        exchange(
            Method::GET,
            "/member-files?uploads=&prefix=lane%2F&max-uploads=1&key-marker=lane%2Fmy%20%2Bfile&upload-id-marker=x%2B%2F%3D",
            200,
            "<ListMultipartUploadsResult><IsTruncated>false</IsTruncated></ListMultipartUploadsResult>",
        ),
    ]);
    block_on(async {
        let page = client
            .list_multipart(BUCKET, "lane/", None, 1)
            .await
            .unwrap();
        assert_eq!(
            page.uploads,
            [ListedUpload {
                key: "lane/my +file".into(),
                upload_id: "x+/=".into(),
                initiated: "2026-12-03T08:30:45.123Z".into(),
            }]
        );
        let last = client
            .list_multipart(BUCKET, "lane/", page.next.as_ref(), 1)
            .await
            .unwrap();
        assert!(last.uploads.is_empty());
        assert!(last.next.is_none());
    });
}

#[test]
fn refuses_multipart_listings_with_out_of_scope_keys_or_incomplete_pagination() {
    for output in [
        "<IsTruncated>false</IsTruncated><Upload><Key>outside/file</Key>         <UploadId>id</UploadId><Initiated>2026-12-03T08:30:45Z</Initiated></Upload>",
        "<IsTruncated>true</IsTruncated><NextKeyMarker>lane/file</NextKeyMarker>",
    ] {
        let client = client([exchange(
            Method::GET,
            "/member-files?uploads=&prefix=lane%2F&max-uploads=1",
            200,
            &format!("<ListMultipartUploadsResult>{output}</ListMultipartUploadsResult>"),
        )]);
        assert!(matches!(
            block_on(client.list_multipart(BUCKET, "lane/", None, 1)),
            Err(Error::InvalidResponse(_))
        ));
    }
}
