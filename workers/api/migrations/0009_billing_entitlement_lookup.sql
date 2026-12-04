-- Match the entitlement lookup while leaving abandoned checkouts out of the index.
CREATE INDEX billing_checkouts_entitlement_lookup ON billing_checkouts(sub, issuer)
    WHERE state != 'closed' OR stripe_subscription IS NOT NULL;
