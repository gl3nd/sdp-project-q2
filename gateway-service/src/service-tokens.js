import { AsyncLocalStorage } from 'node:async_hooks'
import { createHmac, createPrivateKey, sign } from 'node:crypto'
import { readFileSync } from 'node:fs'

const telemetryPrincipal = new AsyncLocalStorage()
const keys = { 'arol-ai': 'AI_SERVICE_TOKEN_KEY', 'telemetry-mcp': 'TELEMETRY_MCP_TOKEN_KEY' }

// EdDSA when the gateway has its own Ed25519 key: verifiers then hold only the
// public key and cannot mint gateway tokens. HS256 with the audience's shared
// secret remains the fallback during migration.
function setting(name) {
  const file = process.env[`${name}_FILE`]
  if (file) {
    try {
      return readFileSync(file, 'utf8').trim()
    } catch {
      return ''
    }
  }
  // A PEM in an env file is usually written on one line with literal \n.
  return (process.env[name] ?? '').replaceAll('\\n', '\n').trim()
}

function gatewaySigningKey() {
  const pem = setting('GATEWAY_SERVICE_TOKEN_SIGNING_KEY')
  const kid = setting('GATEWAY_SERVICE_TOKEN_KEY_ID')
  return pem && kid ? { key: createPrivateKey(pem), kid } : null
}

export function requireServiceTokens() {
  return process.env.AROL_REQUIRE_SERVICE_TOKENS === '1'
}

export function setTelemetryPrincipal(principal) {
  telemetryPrincipal.enterWith(principal)
}

export function telemetryAuth(machineId) {
  const principal = telemetryPrincipal.getStore()
  if (!principal && !requireServiceTokens()) return {}
  return serviceAuthorization('telemetry-mcp', principal, machineId)
}

export function serviceAuthorization(audience, principal, machineId) {
  const signing = gatewaySigningKey()
  const key = process.env.AROL_SERVICE_TOKEN_ALGORITHM?.toUpperCase() === 'EDDSA'
    ? ''
    : setting(keys[audience])
  if (!signing && !key && !requireServiceTokens()) return {}
  if (!signing && Buffer.byteLength(key) < 32) {
    throw new Error('A service token key is missing or too short.')
  }
  const now = Math.floor(Date.now() / 1000)
  const hasRestriction = principal?.hasMachineRestriction
  const allowed = hasRestriction ? [...principal.machineIds] : null
  const machines = machineId
    ? principal && (!hasRestriction || allowed.includes(machineId)) ? [machineId] : []
    : allowed
  const claims = {
    iss: 'arol-gateway',
    aud: audience,
    sub: principal?.subject ?? 'arol-gateway',
    iat: now,
    exp: now + 60,
    roles: principal?.roles ?? [],
    machines,
    company: principal?.companyId ?? null,
    user: principal?.userId ?? null,
    visibility: principal?.visibility ?? null,
    staff: principal?.isAdmin === true,
  }
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')
  if (signing) {
    const content = `${encode({ alg: 'EdDSA', typ: 'JWT', kid: signing.kid })}.${encode(claims)}`
    const signature = sign(null, Buffer.from(content), signing.key).toString('base64url')
    return { Authorization: `Bearer ${content}.${signature}` }
  }
  const content = `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(claims)}`
  const signature = createHmac('sha256', key).update(content).digest('base64url')
  return { Authorization: `Bearer ${content}.${signature}` }
}
