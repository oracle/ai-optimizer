# Oracle AI Optimizer Helm Chart

This Helm chart deploys the Oracle AI Optimizer, a comprehensive GenAI/RAG platform combining a Streamlit client, FastAPI server, and Oracle AI Database integration.

## Overview

The Oracle AI Optimizer enables developers and data scientists to explore Large Language Models (LLMs) with Retrieval-Augmented Generation (RAG) capabilities, leveraging Oracle AI Database for vector search and SelectAI features.

**Architecture Components:**
- **Server**: FastAPI-based REST API server with LangGraph agent orchestration
- **Client**: Streamlit web UI for interactive chat, testing, and configuration
- **Database**: Required for persistence using Oracle Autonomous Database (ADB-S, ADB-FREE), Single Instance Database (SIDB-FREE), or an external Oracle AI Database
- **Ollama** (optional): Local LLM deployment for on-premises inference

## Prerequisites

- Kubernetes 1.23+
- Helm 3.0+
- Oracle Database (one of):
  - Autonomous Database Shared (ADB-S) - requires OCI account
  - Containerized Autonomous Database FREE (ADB-FREE)
  - Containerized Single Instance Database FREE (SIDB-FREE)
  - Bring-Your-Own Database with AI Vector Search enabled
- (Optional) Oracle Database Operator for ADB-S integration
- (Optional) Storage class for persistent volumes (if using containerized databases)

When installing from a working copy of the repository (rather than from the published Helm repo), register the SigNoz repository and fetch chart dependencies once:

```bash
helm repo add --force-update signoz https://charts.signoz.io
helm dependency build
```

`helm dependency build` resolves tarballs by repository URL against `helm repo list`; without the `helm repo add` step it fails with `no repository definition for https://charts.signoz.io` even when `Chart.lock` is committed. `--force-update` makes the add idempotent.

This downloads the SigNoz subchart referenced in `Chart.yaml` into `helm/charts/`, using the digest pinned in `Chart.lock`. The tarball is gitignored; rerun both commands after pulling upstream changes that bump dependency versions. Use `helm dependency update` instead of `build` if `Chart.lock` is missing or you intentionally want to re-resolve. Skip these steps entirely when installing from the published `ai-optimizer/ai-optimizer` repo — the released chart is packaged with dependencies already embedded.

## Quick Start

### 1. Create the API Secret

Create a secure API key for server-client authentication:

```bash
export API_KEY=$(openssl rand -base64 32)
kubectl create secret generic ai-optimizer-api \
  --from-literal=apiKey="$API_KEY"
```

### 2. Basic Installation (with Ollama and SIDB-FREE)

```bash
helm install ai-optimizer . \
  --values examples/values-kind-sidb-free.yaml
```

### 3. Access the Application

```bash
# Port forward the client (Streamlit UI)
kubectl port-forward svc/ai-optimizer-client 8501:8501

# Visit in browser
open https://localhost:8501
```

## Installation Examples

### Example 1: Local Development (KinD with SIDB-FREE)

```bash
helm install ai-optimizer . \
  --values examples/values-kind-sidb-free.yaml
```

### Example 2: Local Development (KinD with ADB-FREE)

```bash
helm install ai-optimizer . \
  --values examples/values-kind-adb-free.yaml
```

### Example 3: Production with External ADB-S

First, create necessary secrets:

```bash
# Create the API authentication secret
kubectl create secret generic ai-optimizer-api \
  --from-literal=apiKey="$API_KEY"

# Create database authentication secret
kubectl create secret generic db-authn \
  --from-literal=username=AI_OPTIMIZER \
  --from-literal=password='YourSecurePassword123!' \
  --from-literal=service='adb_service_high'

# Create an OCI config Secret for the AI Optimizer Server.
# The packaged helper requires Python 3 but no third-party Python packages.
python3 scripts/oci_config.py \
  --config ~/.oci/config \
  --secret-name oci-config-file |
  kubectl apply -f -
```

Set the database OCID, TNS service name, and OCI region in
`examples/values-adb-s.yaml`, then install:

```bash
helm install ai-optimizer . \
  --values examples/values-adb-s.yaml
```

### Example 4: Production with OpenAI Integration

This example uses the `ai-optimizer-api`, `db-authn`, and `oci-config-file`
Secrets created in Example 3.

```bash
# Create OpenAI API key secret
kubectl create secret generic openai-secret \
  --from-literal=apiKey='sk-...'

helm install ai-optimizer . \
  --values examples/values-adb-s.yaml \
  --values examples/overlays/openai.yaml
```

### Example 5: High Availability with Autoscaling

This example uses the `ai-optimizer-api`, `db-authn`, and `oci-config-file`
Secrets created in Example 3.

```bash
helm install ai-optimizer . \
  --values examples/values-adb-s.yaml \
  --values examples/overlays/high-availability.yaml
```

> **Embed pipeline + multi-replica.** `GET /v1/embed/jobs/{job_id}`
> works across replicas because job state is persisted in the CORE
> database (`aio_embed_jobs`). The pipeline body, however, runs on
> the pod that accepted the `POST /v1/embed/` and reads the corpus
> from a per-pod `emptyDir` volume — so a client's
> `POST /v1/embed/local/store` and the subsequent `POST /v1/embed/`
> must land on the same pod. Configure your LB or ingress for
> sticky / session-affinity routing (e.g. Nginx ingress
> `nginx.ingress.kubernetes.io/affinity: cookie`) when running
> `server.replicaCount > 1`. If a pod crashes mid-pipeline, the
> per-pod heartbeat stops and the cross-pod reaper marks the
> orphaned row `failed` within ~3 minutes so polling clients
> observe a terminal state instead of polling indefinitely.

Agent, task, and pipeline jobs use a different execution path. The chart creates
an Oracle Transactional Event Queue during privileged database initialization
and runs a separate `automation-worker` Deployment. Oracle owns competing-worker
delivery and rollback redelivery; job state and history remain in CORE tables.
Scale that worker independently from the API:

```yaml
server:
  automation:
    worker:
      enabled: true
      replicaCount: 2
      concurrency: 3
      dequeueWaitSeconds: 5
      heartbeatSeconds: 10
      resources: {}
      nodeSelector: {}
      affinity: {}
      tolerations: []
```

Set the CORE database pool size to at least the worker concurrency plus four.
Disabling the worker does not discard submitted work: messages remain durable in
TXEventQ, and the Agents job-history view reports that no worker is currently
available.

The worker pod has the `app.kubernetes.io/component: automation-worker` label,
which operators can select in their network policies. Kubernetes sandbox execution
is disabled by default and requires pre-existing, enforced network policies in
dedicated sandbox namespaces; the chart does not create those policies. The worker
uses the server image, while sandbox Jobs use the image in an approved execution
profile. See [automation definitions](../docs/content/server/automation-definitions.mdx)
for sandbox and upgrade requirements.

### Example 5b: OKE Hands-On Demo with 50 Attendees

For a workshop where attendees concurrently use chat, Vector Search, NL2SQL,
and document embedding, keep the server single-replica unless sticky routing
has been configured and tested. After the OpenTofu stack has applied, layer
the demo capacity overlay onto the existing release:

```bash
helm upgrade ai-optimizer . \
  --reuse-values \
  --values examples/overlays/oke-demo-50.yaml
```

The overlay raises the server client cache and database pool, adds explicit
pod resources, and relaxes the Streamlit probe timeout for demo load. It does
not configure database credentials, model credentials, ingress hosts, or sticky
routing.

### Example 6: Ingress with TLS

This example uses the `ai-optimizer-api`, `db-authn`, and `oci-config-file`
Secrets created in Example 3. Set the deployment hostnames in
`examples/overlays/ingress-tls.yaml` before installing.

```bash
# Create TLS secret
kubectl create secret tls ai-optimizer-tls \
  --cert=path/to/tls.crt \
  --key=path/to/tls.key

helm install ai-optimizer . \
  --values examples/values-adb-s.yaml \
  --values examples/overlays/ingress-tls.yaml
```

## Configuration

### Global Configuration

| Parameter | Description | Default |
|-----------|-------------|---------|
| `global.api.apiKey` | API key for server authentication (required if secretName not set) | `""` |
| `global.api.secretName` | Name of existing Secret containing API key | `""` |
| `global.api.secretKey` | Key within Secret containing API key | `"apiKey"` |
| `global.baseUrlPath` | Base URL path for all services | `"/"` |

**Note**: You must specify either `global.api.apiKey` OR `global.api.secretName`, but not both.

### Server Configuration

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.replicaCount` | Number of server pods (when autoscaling disabled) | `1` |
| `server.image.repository` | Server container image repository | `localhost/ai-optimizer-server` |
| `server.image.tag` | Server container image tag; empty defaults to `appVersion` | `""` |
| `server.image.pullPolicy` | Image pull policy | `IfNotPresent` |
| `server.service.type` | Kubernetes service type | `ClusterIP` |
| `server.resources` | CPU/Memory resource requests and limits | `{}` |

#### Server Autoscaling

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.autoscaling.enabled` | Enable HorizontalPodAutoscaler | `false` |
| `server.autoscaling.minReplicas` | Minimum replicas | `1` |
| `server.autoscaling.maxReplicas` | Maximum replicas | `100` |
| `server.autoscaling.targetCPUUtilizationPercentage` | Target CPU % | `80` |
| `server.autoscaling.targetMemoryUtilizationPercentage` | Target Memory % | `80` |

#### Server Database Configuration

| Parameter | Description | Default | Options |
|-----------|-------------|---------|---------|
| `server.database.type` | Required Oracle Database mode | `""` (invalid until set) | `SIDB-FREE`, `ADB-FREE`, `ADB-S`, `OTHER` |
| `server.database.image.repository` | Container image for SIDB/ADB-FREE | `""` | See examples |
| `server.database.image.tag` | Container image tag for in-cluster DB images | `""` | Required for SIDB-FREE/ADB-FREE |
| `server.database.oci.ocid` | ADB-S OCID (for ADB-S only) | `""` | |
| `server.database.adb.useExisting` | Reuse existing ADB wallet resources | `false` | |
| `server.database.adb.existingWalletSource` | Naming convention for existing ADB wallet Secrets | `""` | `obaas` |
| `server.database.other.dsn` | Full DSN (for OTHER only) | `""` | Either dsn OR (host+port+serviceName) |
| `server.database.other.host` | Database host (for OTHER only) | `""` | Required if dsn not provided |
| `server.database.other.port` | Database port (for OTHER only) | `""` | Required if dsn not provided |
| `server.database.other.serviceName` | Database service name (for OTHER only) | `""` | Required if dsn not provided |
| `server.database.authn.secretName` | Secret with DB credentials | `""` | Empty defaults to `<fullname>-db-authn`; auto-generated if not exists |
| `server.database.authn.usernameKey` | Key for username in secret | `"username"` | |
| `server.database.authn.passwordKey` | Key for password in secret | `"password"` | |
| `server.database.authn.serviceKey` | Key for connection string in secret | `"service"` | |
| `server.database.privAuthn.secretName` | Secret with privileged user password | `""` | Empty defaults to `<fullname>-db-priv-authn`; for user creation |
| `server.database.privAuthn.usernameKey` | Key for privileged username | `"username"` | |
| `server.database.privAuthn.passwordKey` | Key for privileged password | `"password"` | |

**Database Types:**
- **SIDB-FREE**: Oracle AI Database Free (containerized single instance)
- **ADB-FREE**: Autonomous Oracle AI Database Free (containerized)
- **ADB-S**: Autonomous Database Shared (managed OCI service)
- **OTHER**: External/bring-your-own database (requires host, port, and serviceName)

The chart rejects an empty database type.

When AI Optimizer is installed as the OBaaS subchart and both use the same ADB-S,
set `server.database.adb.useExisting=true` and
`server.database.adb.existingWalletSource=obaas`. AI Optimizer then reuses the
OBaaS wallet Secrets for the release. Explicit ADB wallet Secret names take
precedence when supplied.

#### Server OCI Configuration

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.ociConfig.oke` | Enable OKE Workload Identity Principals | `false` |
| `server.ociConfig.tenancy` | OCI Tenancy OCID | `""` |
| `server.ociConfig.user` | OCI User OCID | `""` |
| `server.ociConfig.fingerprint` | OCI API Key Fingerprint | `""` |
| `server.ociConfig.region` | OCI Region | `""` |
| `server.ociConfig.fileSecretName` | Secret with OCI config file and keys | `""` |
| `server.ociConfig.keySecretName` | Secret with single API key (for operator) | `""` |

Use `scripts/oci_config.py` to create the `fileSecretName` secret from your `~/.oci/config`.

#### Server Model Configuration

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.models.openai.secretName` | Secret containing OpenAI API key | `""` |
| `server.models.openai.secretKey` | Key within secret | `"apiKey"` |
| `server.models.perplexity.secretName` | Secret containing Perplexity API key | `""` |
| `server.models.perplexity.secretKey` | Key within secret | `"apiKey"` |
| `server.models.cohere.secretName` | Secret containing Cohere API key | `""` |
| `server.models.cohere.secretKey` | Key within secret | `"apiKey"` |

#### Server Service Account

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.serviceAccount.create` | Create the dedicated Server service account | `true` |
| `server.serviceAccount.name` | Service account name; generated when empty | `""` |
| `server.serviceAccount.automountServiceAccountToken` | Mount a token for workload identity | `false` |

#### Server Ingress

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.ingress.enabled` | Enable Ingress resource | `false` |
| `server.ingress.className` | IngressClass name | `nginx` |
| `server.ingress.annotations` | Ingress annotations | See values.yaml |
| `server.ingress.tls` | TLS configuration | `[]` |

#### Server Probes

| Parameter | Description | Default |
|-----------|-------------|---------|
| `server.livenessProbe.enabled` | Enable liveness probe | `true` |
| `server.livenessProbe.initialDelaySeconds` | Initial delay | `10` |
| `server.livenessProbe.periodSeconds` | Check period | `30` |
| `server.livenessProbe.timeoutSeconds` | Timeout | `5` |
| `server.livenessProbe.failureThreshold` | Failure threshold | `3` |
| `server.readinessProbe.enabled` | Enable readiness probe | `true` |
| `server.readinessProbe.initialDelaySeconds` | Initial delay | `10` |
| `server.readinessProbe.periodSeconds` | Check period | `15` |

### Client Configuration

| Parameter | Description | Default |
|-----------|-------------|---------|
| `client.enabled` | Enable client deployment | `true` |
| `client.replicaCount` | Number of client pods | `1` |
| `client.image.repository` | Client container image | `localhost/ai-optimizer-client` |
| `client.image.tag` | Client container image tag; empty defaults to `appVersion` | `""` |
| `client.service.type` | Kubernetes service type | `ClusterIP` |
| `client.cookieSecret` | Explicit chart-managed cookie-signing value | `""` (generated when both cookie settings are empty) |
| `client.cookieSecretName` | Pre-existing cookie-signing Secret | `""` |
| `client.cookieSecretKey` | Key in the cookie-signing Secret | `"cookieSecret"` |

`client.cookieSecret` and `client.cookieSecretName` are mutually exclusive. A
live Helm install generates the default Secret once and reads it back.

#### Client Autoscaling

Same structure as server autoscaling (see above).

#### Client Ingress

| Parameter | Description | Default |
|-----------|-------------|---------|
| `client.ingress.enabled` | Enable Ingress resource | `false` |
| `client.ingress.className` | IngressClass name | `nginx` |
| `client.ingress.annotations` | Ingress annotations | See values.yaml |
| `client.ingress.tls` | TLS configuration | `[]` |

### Ollama Configuration (Optional Local LLM)

| Parameter | Description | Default |
|-----------|-------------|---------|
| `ollama.enabled` | Enable Ollama deployment | `false` |
| `ollama.replicaCount` | Number of Ollama pods | `1` |
| `ollama.image.repository` | Ollama image | `docker.io/ollama/ollama` |
| `ollama.image.tag` | Ollama image tag | `0.23.1` |
| `ollama.models.enabled` | Auto-pull models on startup | `true` |
| `ollama.models.modelPullList` | List of models to pull | `[granite4.1:8b, mxbai-embed-large]` |
| `ollama.resources` | Resource requests/limits (GPU support) | `{}` |

**Note**: For GPU support, set:
```yaml
ollama:
  resources:
    limits:
      nvidia.com/gpu: 1
  nodeSelector:
    accelerator: nvidia-tesla-t4
  tolerations:
    - key: nvidia.com/gpu
      operator: Exists
```

## Advanced Configuration

### Using External Secrets

Instead of providing `global.api.apiKey` directly, reference an existing secret:

```bash
kubectl create secret generic my-api-secret --from-literal=apiKey="your-secure-key"

helm install ai-optimizer . \
  --set global.api.secretName="my-api-secret"
```

### Custom Volume Mounts

Add custom volumes and volume mounts:

```yaml
server:
  volumes:
    - name: custom-config
      configMap:
        name: my-custom-config
  volumeMounts:
    - name: custom-config
      mountPath: /app/config
      readOnly: true
```

### Node Affinity and Tolerations

Schedule pods on specific nodes:

```yaml
server:
  nodeSelector:
    disktype: ssd
    zone: us-west-1a
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchExpressions:
              - key: app.kubernetes.io/component
                operator: In
                values:
                  - server
          topologyKey: "kubernetes.io/hostname"
  tolerations:
    - key: "dedicated"
      operator: "Equal"
      value: "ai-workloads"
      effect: "NoSchedule"
```

### Persistent Storage for Databases

SIDB-FREE and ADB-FREE store their data in the container by default. Enable persistence to create a PersistentVolumeClaim and retain data when the database Pod is replaced:

```yaml
server:
  database:
    type: "SIDB-FREE"
    image:
      repository: container-registry.oracle.com/database/free
      tag: "<pinned-database-version>"
    persistence:
      enabled: true
      storageClass: "fast-ssd"
      size: 50Gi
```

Omit `storageClass` to use the cluster default. The claim is retained on uninstall by default. Set `global.cleanupPVCs=true` when Helm should delete it with the release.

## Upgrading

### Standard Upgrade

```bash
helm upgrade ai-optimizer . \
  --reuse-values
```

### Upgrade with New Values

```bash
helm upgrade ai-optimizer . \
  --values my-custom-values.yaml
```

### View Pending Changes

```bash
helm diff upgrade ai-optimizer . --values my-custom-values.yaml
```

## Uninstalling

```bash
helm uninstall ai-optimizer
```

When `signoz.enabled=true`, the chart runs a `pre-delete` cleanup hook that
removes the SigNoz ClickHouseInstallation and active ClickHouse resources
created by the operator. PVCs are retained by default. Set
`global.cleanupPVCs=true` before uninstall to delete chart-managed database
data PVCs and SigNoz PVCs with their telemetry data.

**Note**: Secrets with `helm.sh/resource-policy: keep` annotation (like database credentials) will be retained. Delete them manually if needed:

```bash
# Resolved names follow the chart's fullname helper; for release "ai-optimizer"
# with the default name, these are typically "ai-optimizer-db-authn" and
# "ai-optimizer-db-priv-authn". Adjust for your release name.
kubectl delete secret <release>-db-authn <release>-db-priv-authn
```

## Troubleshooting

### Check Pod Status

```bash
kubectl get pods -l app.kubernetes.io/name=ai-optimizer
```

### View Server Logs

```bash
kubectl logs -l app.kubernetes.io/component=server -f
```

### View Client Logs

```bash
kubectl logs -l app.kubernetes.io/component=client -f
```

### Check Database Connection

```bash
# Exec into server pod
kubectl exec -it deployment/ai-optimizer-server -- /bin/sh

# Test database connection
python -c "import oracledb; print('DB driver loaded')"
```

### Common Issues

#### 1. API Key Not Set

**Error**: `You must specify either global.api.apiKey or global.api.secretName`

**Solution**: Provide API key via `--set global.api.apiKey="..."` or reference existing secret.

#### 2. Database Connection Fails

**Error**: `ORA-12154: TNS:could not resolve the connect identifier`

**Solution**:
- For ADB-S: Verify wallet secret is created by database operator
- For SIDB/ADB-FREE: Check database pod is running and service is accessible
- Verify connection string in secret: `kubectl get secret <release>-db-authn -o yaml` (or the operator-provided name if `server.database.authn.secretName` is set)

#### 3. Image Pull Errors

**Error**: `ImagePullBackOff`

**Solution**:
- For local images: Ensure images are built and available in cluster
- For Oracle Registry: Images are built on the fly; buildkit pod should be completed before further troubleshooting

#### 4. Probes Failing

**Error**: `Readiness probe failed`

**Solution**: Increase probe timeouts or disable:
```yaml
server:
  readinessProbe:
    enabled: false
# Or increase thresholds
  readinessProbe:
    failureThreshold: 10
    timeoutSeconds: 30
```

#### 5. OCI Operator CRD Not Found

**Error**: `no matches for kind "AutonomousDatabase"`

**Solution**: Install Oracle Database Operator:
```bash
kubectl apply -f https://raw.githubusercontent.com/oracle/oracle-database-operator/main/oracle-database-operator.yaml
```

## Security Considerations

1. **API Keys**: Always use Kubernetes Secrets, never commit API keys to version control
2. **Database Passwords**: Auto-generated passwords are pseudo-random; for production, provide your own secure passwords
3. **TLS**: Enable TLS on Ingress resources for production
4. **Network Policies**: Consider adding NetworkPolicies to restrict pod-to-pod communication
5. **Pod Security**: Chart enforces security best practices:
   - Non-root execution (`runAsUser: 10001`)
   - Read-only root filesystem
   - Capabilities dropped
6. **RBAC**: For ADB-S integration, ensure proper OCI IAM policies are configured

## Values Schema

For a complete list of all configuration options, see:
- [values.yaml](./values.yaml) - Default values with inline documentation
- [examples/](./examples/) - Example configurations

## Support

- GitHub Issues: https://github.com/oracle/ai-optimizer/issues
- Documentation: https://github.com/oracle/ai-optimizer
- License: Universal Permissive License v1.0

## Chart Metadata

- **Type**: application
- **Maintainer**: Oracle (obaas_ww@oracle.com)
