// Front door of the public ITBI MCP server: rate-limits each client and forwards /mcp
// to a small pool of containers running scripts/itbi_mcp.py over Streamable HTTP.
import { DurableObject } from "cloudflare:workers";

const PORTA = 8080;
// The server is stateless, so any instance can answer any request.
const POOL = 2;
const INATIVIDADE_MS = 10 * 60 * 1000;

export class ItbiContainer extends DurableObject<Env> {
  private pronto?: Promise<void>;

  async fetch(request: Request): Promise<Response> {
    const container = this.ctx.container;
    if (!container) return new Response("Contêiner não configurado.", { status: 500 });
    if (!container.running) {
      this.pronto = undefined;
      container.start({ image: container.images.base, instance: "standard-1", enableInternet: false });
    }
    // Concurrent requests during a cold start share one readiness wait.
    this.pronto ??= aguardarSaude(container.getTcpPort(PORTA)).catch((erro) => {
      this.pronto = undefined;
      throw erro;
    });
    await this.pronto;
    await container.setInactivityTimeout(INATIVIDADE_MS);
    return container.getTcpPort(PORTA).fetch(request);
  }
}

// start() returns before the server listens; poll /health until it answers.
async function aguardarSaude(porta: Fetcher): Promise<void> {
  for (let i = 0; i < 100; i++) {
    try {
      const resposta = await porta.fetch("http://container/health", { signal: AbortSignal.timeout(1000) });
      if (resposta.ok) return;
    } catch {
      // Not listening yet.
    }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error("O servidor MCP não respondeu a /health.");
}

export default {
  async fetch(request, env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (pathname !== "/mcp" && pathname !== "/health") {
      return new Response("Servidor MCP do ITBI São Paulo. Conecte seu cliente a /mcp.\n", { status: 404 });
    }
    const cliente = request.headers.get("cf-connecting-ip") ?? "desconhecido";
    const { success } = await env.LIMITE.limit({ key: cliente });
    if (!success) {
      return new Response("Muitas requisições. Tente novamente em um minuto.\n", {
        status: 429,
        headers: { "retry-after": "60" },
      });
    }
    const instancia = env.ITBI.getByName(`pool-${Math.floor(Math.random() * POOL)}`);
    return instancia.fetch(request);
  },
} satisfies ExportedHandler<Env>;
