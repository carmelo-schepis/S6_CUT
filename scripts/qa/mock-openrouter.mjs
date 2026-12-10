/**
 * Compose service that answers OpenRouter's connection test inside an isolated
 * provider-failure stack, so the fixture key never leaves it. Needs `--build`.
 */
export const mockOpenRouterUrl = "http://mock-openrouter:4010";
export const mockOpenRouterService = `  mock-openrouter:
    build:
      context: .
      dockerfile: engine/Dockerfile
    entrypoint: ["python", "/mock/server.py"]
    volumes:
      - ./tests/fixtures/mock-openrouter/server.py:/mock/server.py:ro
    networks:
      - private
`;
