use super::email;

pub(super) struct Invites {
    open: bool,
    addresses: Vec<String>,
}

impl Invites {
    pub(super) fn parse(
        staging: Option<&str>,
        allowlist: Option<&str>,
        open: Option<&str>,
    ) -> Option<Self> {
        let open = open == Some("true");
        let mut addresses = Vec::new();
        let entries = staging
            .into_iter()
            .chain(allowlist.into_iter().flat_map(|list| {
                list.split(|c: char| c == ',' || c.is_whitespace())
                    .filter(|entry| !entry.is_empty())
            }))
            .filter(|entry| !entry.trim().is_empty());
        for entry in entries {
            addresses.push(email(entry)?);
        }
        Some(Self { open, addresses })
    }

    pub(super) fn admit<'a>(&self, address: &'a str) -> Option<Invited<'a>> {
        (self.open || self.addresses.iter().any(|invited| invited == address))
            .then_some(Invited(address))
    }
}

pub(super) struct Invited<'a>(&'a str);

impl<'a> Invited<'a> {
    pub(super) fn as_str(&self) -> &'a str {
        self.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sign_up_is_closed_unless_explicitly_opened() {
        let closed = Invites::parse(
            Some("fixture@EXAMPLE.test"),
            Some("owner@example.test, tester@example.test\nsecond@example.test"),
            None,
        )
        .unwrap();
        for invited in [
            "fixture@example.test",
            "owner@example.test",
            "tester@example.test",
            "second@example.test",
        ] {
            assert!(closed.admit(invited).is_some(), "{invited}");
        }
        for stranger in ["stranger@example.test", "owner@example.test.evil", ""] {
            assert!(closed.admit(stranger).is_none(), "{stranger}");
        }
        for open in [None, Some("false"), Some("TRUE"), Some("1"), Some("true ")] {
            assert!(
                Invites::parse(None, None, open)
                    .unwrap()
                    .admit("owner@example.test")
                    .is_none(),
                "{open:?}"
            );
        }
        assert!(Invites::parse(None, None, Some("true"))
            .unwrap()
            .admit("anyone@example.test")
            .is_some());
        assert!(Invites::parse(None, Some("owner@example.test,not-an-email"), None).is_none());
    }
}
