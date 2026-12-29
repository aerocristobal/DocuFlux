# TLS Certificates Directory

This directory stores TLS certificates and private keys for securing inter-service communication.

**Epic 24.1: Redis TLS Configuration with CA Certificates**

## Structure

```
deploy/certs/
├── redis/           # Redis TLS certificates
│   ├── ca.crt       # Certificate Authority (public)
│   ├── ca.key       # CA private key (SECRET - never commit!)
│   ├── redis.crt    # Redis server certificate (public)
│   └── redis.key    # Redis server private key (SECRET - never commit!)
└── .gitignore       # Prevents committing private keys
```

## Generating Certificates

### Development (Self-Signed)

For local development and testing:

```bash
# Generate self-signed certificates (10-year validity)
./scripts/generate-redis-certs.sh

# Verify generation
ls -la deploy/certs/redis/
```

## Certificate Details

### CA Certificate (`ca.crt`)
- **Purpose**: Root certificate authority for internal PKI
- **Validity**: 10 years (`scripts/generate-redis-certs.sh`)
- **Distribution**: Must be trusted by all services connecting to Redis

### Redis Server Certificate (`redis.crt`)
- **Purpose**: Authenticates Redis server to clients
- **Subject Alternative Names**:
  - DNS: redis, localhost
  - IP: 127.0.0.1
- **Key Usage**: digitalSignature, keyEncipherment, serverAuth

## Security Notes

⚠️ **CRITICAL: Private Keys**
- `.key` files contain private keys and MUST NEVER be committed to version control
- `.gitignore` is configured to prevent accidental commits
- Store production private keys in secrets management (Docker secrets, HashiCorp Vault, etc.)

⚠️ **Certificate Rotation**
- Development certificates: Rotate annually or when compromised. The generator does not overwrite existing files and `renew-redis-certs.sh` therefore cannot replace them; move `deploy/certs/redis` aside first
- Check expiration: `openssl x509 -in deploy/certs/redis/redis.crt -noout -dates`

## Verifying TLS Connection

Redis is not published to the host, and `docker-compose.tls.yml` serves TLS on
port 6380. The overlay is incomplete; read
[Certificate Management](../../docs/CERTIFICATE_MANAGEMENT.md) first. The
examples below run where `redis` resolves, inside the Compose network.

### Test Redis TLS Connection

```bash
docker compose -f docker-compose.yml -f docker-compose.tls.yml exec redis \
  redis-cli -p 6380 --tls --cacert /certs/redis/ca.crt -a "$REDIS_PASSWORD" ping

# Expected output: PONG
```

### Test Python Connection

```python
import os
import redis

client = redis.Redis(
    host='redis',
    port=6380,
    password=os.environ['REDIS_PASSWORD'],
    ssl=True,
    ssl_ca_certs='/certs/redis/ca.crt',
    ssl_cert_reqs='required'
)

print(client.ping())  # Should print True
```

## Troubleshooting

### Certificate Verification Failed

```
Error: certificate verify failed
```

**Solution**: Ensure CA certificate is properly installed and trusted:
```bash
openssl verify -CAfile deploy/certs/redis/ca.crt deploy/certs/redis/redis.crt
```

### Connection Refused

```
Error: Connection refused
```

**Solution**: Check Redis is running with TLS enabled:
```bash
docker compose logs redis | grep TLS
```

### Hostname Mismatch

```
Error: Hostname 'redis' doesn't match certificate
```

**Solution**: Regenerate certificates with correct Subject Alternative Names.

## Related Documentation

- [Certificate Management](../../docs/CERTIFICATE_MANAGEMENT.md)
- **Certificate Generation**: `scripts/generate-redis-certs.sh`
- **Epic 24**: Encryption in Transit with Redis TLS
- **Redis TLS Docs**: https://redis.io/docs/management/security/encryption/
