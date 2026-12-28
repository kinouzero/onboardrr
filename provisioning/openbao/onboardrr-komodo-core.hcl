path "komodo/data/variables" {
  capabilities = ["read"]
}

path "hosts/data/common/USER" {
  capabilities = ["read"]
}

path "services/data/storage/IP" {
  capabilities = ["read"]
}

# The managed role omits the default policy, including its self-service token rules.
path "auth/token/lookup-self" {
  capabilities = ["read"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}

path "auth/token/revoke-self" {
  capabilities = ["update"]
}
