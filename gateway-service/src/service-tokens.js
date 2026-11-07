import { AsyncLocalStorage } from 'node:async_hooks'
import { createHmac } from 'node:crypto'

const telemetryPrincipal = new AsyncLocalStorage()
const keys = { 'arol-ai': 'AI_SERVICE_TOKEN_KEY', 'telemetry-mcp': 'TELEMETRY_MCP_TOKEN_KEY' }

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
  const key = process.env[keys[audience]] ?? ''
  if (!key && !requireServiceTokens()) return {}
  if (Buffer.byteLength(key) < 32) throw new Error('A service token key is missing or too short.')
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
  const content = `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(claims)}`
  const signature = createHmac('sha256', key).update(content).digest('base64url')
  return { Authorization: `Bearer ${content}.${signature}` }
}
