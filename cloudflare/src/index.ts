// re.cernum.ia.br: the Explorer's static files are served as Worker assets without running
// this code; /mcp and /health (run_worker_first) are rate-limited per client and forwarded to
// a small pool of containers running scripts/itbi_mcp.py over Streamable HTTP.
import { DurableObject } from "cloudflare:workers";

const PORTA = 8080;
// The server is stateless, so any instance can answer any request. One basic instance
// (1/4 vCPU, 1 GiB) answers typical queries in well under a second; raise POOL if traffic grows.
const POOL = 1;
// Billing runs while the container is awake: sleep soon after the last call.
const INATIVIDADE_MS = 5 * 60 * 1000;

export class ItbiContainer extends DurableObject<Env> {
  private pronto?: Promise<void>;
  private imagemConferida?: Promise<void>;

  async fetch(request: Request): Promise<Response> {
    const container = this.ctx.container;
    if (!container) return new Response("Contêiner não configurado.", { status: 500 });
    // A deploy restarts this object but not a container that is still awake: it would keep serving
    // the old image until it sleeps. Check once per object start and replace a stale container.
    this.imagemConferida ??= this.substituirSeAntigo(container);
    await this.imagemConferida;
    if (!container.running) {
      this.pronto = undefined;
      container.start({ image: container.images.base, instance: "basic", enableInternet: false });
    }
    // Concurrent requests during a cold start share one readiness wait.
    this.pronto ??= aguardarSaude(container.getTcpPort(PORTA)).catch((erro) => {
      this.pronto = undefined;
      throw erro;
    });
    await this.pronto;
    await container.setInactivityTimeout(INATIVIDADE_MS);
    // The container port only speaks plain HTTP; the hop is already private to Cloudflare.
    const { pathname, search } = new URL(request.url);
    return container.getTcpPort(PORTA).fetch(new Request(`http://container${pathname}${search}`, request));
  }

  private async substituirSeAntigo(container: Container): Promise<void> {
    if (!container.running) return;
    const info = await container.inspect();
    console.log(JSON.stringify({ imagem_em_execucao: info?.image, imagem_atual: container.images.base }));
    if (info && info.image !== container.images.base) {
      this.pronto = undefined;
      await container.destroy();
    }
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
    if (pathname !== "/mcp" && pathname !== "/health") return env.ASSETS.fetch(request);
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
