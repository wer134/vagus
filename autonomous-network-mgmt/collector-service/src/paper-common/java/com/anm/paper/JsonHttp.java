package com.anm.paper;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.concurrent.Executors;

public final class JsonHttp {
    private JsonHttp() {}

    @FunctionalInterface
    public interface Endpoint { ObjectNode handle(ObjectNode body) throws Exception; }

    public static final class Problem extends RuntimeException {
        public final int status;
        public Problem(int status, String message) {
            super(message);
            this.status = status;
        }
    }

    public static HttpServer server(int port) throws IOException {
        System.setProperty("sun.net.httpserver.nodelay", "true");
        HttpServer server = HttpServer.create(new InetSocketAddress(Wire.env("PAPER_HOST", "127.0.0.1"), port), 64);
        server.setExecutor(Executors.newFixedThreadPool(16));
        return server;
    }

    public static void route(HttpServer server, String path, String method, Endpoint endpoint) {
        server.createContext(path, exchange -> {
            try (exchange) {
                int status = 200;
                ObjectNode response;
                try {
                    if (!path.equals(exchange.getRequestURI().getPath())) throw new Problem(404, "unknown_path");
                    if (!method.equals(exchange.getRequestMethod())) throw new Problem(405, "wrong_method");
                    var bytes = exchange.getRequestBody().readAllBytes();
                    ObjectNode body = bytes.length == 0 ? Wire.object() : Wire.asObject(Wire.JSON.readTree(bytes));
                    response = endpoint.handle(body);
                } catch (Problem e) {
                    status = e.status;
                    response = error(e);
                } catch (IllegalArgumentException | JsonProcessingException e) {
                    status = 400;
                    response = error(e);
                } catch (Exception e) {
                    status = 503;
                    response = error(e);
                }
                byte[] output = Wire.JSON.writeValueAsBytes(response);
                exchange.getResponseHeaders().set("Content-Type", "application/json");
                exchange.sendResponseHeaders(status, output.length);
                exchange.getResponseBody().write(output);
            }
        });
    }

    private static ObjectNode error(Exception e) {
        return Wire.object().put("status", "unknown").put("reason", e.getMessage());
    }

    public static final class Client {
        private final URI base;
        private final Duration timeout;
        private final HttpClient http;

        public Client(String base, int timeoutMs) {
            this.base = URI.create(base);
            this.timeout = Duration.ofMillis(timeoutMs);
            this.http = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).connectTimeout(timeout).build();
        }

        public ObjectNode post(String path, ObjectNode body) throws IOException, InterruptedException {
            HttpRequest request = HttpRequest.newBuilder(base.resolve(path)).timeout(timeout)
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofByteArray(Wire.JSON.writeValueAsBytes(body))).build();
            HttpResponse<byte[]> response = http.send(request, HttpResponse.BodyHandlers.ofByteArray());
            int status = response.statusCode();
            if (status >= 500) throw new IOException("upstream_http_" + status);
            if (status < 200 || status >= 300) throw new Problem(status, "upstream_http_" + status);
            return Wire.asObject(Wire.JSON.readTree(response.body()));
        }
    }
}
