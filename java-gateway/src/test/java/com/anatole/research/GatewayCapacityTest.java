package com.anatole.research;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import jakarta.servlet.ServletInputStream;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.http.ResponseEntity;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.*;

@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT,
    properties = {"server.tomcat.threads.max=8", "server.tomcat.threads.min-spare=1"})
class GatewayCapacityTest {
    static final String TOKEN = "synthetic-capacity-client-token-1234567890";
    static final String SECRET = "synthetic-capacity-service-secret-1234567890";
    static final AtomicInteger upstreamCalls = new AtomicInteger();
    static volatile CountDownLatch entered = new CountDownLatch(0);
    static volatile CountDownLatch release = new CountDownLatch(0);
    static final ExecutorService upstreamThreads = Executors.newCachedThreadPool();
    static final HttpServer upstream;
    static {
        try {
            upstream = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            upstream.setExecutor(upstreamThreads);
            upstream.createContext("/v1", exchange -> {
                upstreamCalls.incrementAndGet();
                entered.countDown();
                try {
                    release.await(15, TimeUnit.SECONDS);
                    byte[] body = "{\"ok\":true}".getBytes(StandardCharsets.UTF_8);
                    exchange.sendResponseHeaders(200, body.length);
                    exchange.getResponseBody().write(body);
                } catch (InterruptedException ex) {
                    Thread.currentThread().interrupt();
                } finally {
                    exchange.close();
                }
            });
            upstream.start();
        } catch (IOException ex) {
            throw new ExceptionInInitializerError(ex);
        }
    }

    @DynamicPropertySource
    static void properties(DynamicPropertyRegistry registry) {
        registry.add("CLIENTS_JSON", () -> "[{\"subject\":\"analyst\",\"tenant\":\"capacity-test\","
            + "\"token_sha256\":\"" + GatewaySecurity.sha256(TOKEN.getBytes(StandardCharsets.UTF_8))
            + "\",\"permissions\":[\"research:read\",\"research:run\"]}]");
        registry.add("SERVICE_SECRET", () -> SECRET);
        registry.add("PYTHON_URL", () -> "http://127.0.0.1:" + upstream.getAddress().getPort());
    }

    @LocalServerPort int port;
    @Autowired ObjectMapper mapper;
    @Autowired GatewayController controller;
    final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(2)).build();

    @BeforeEach
    void reset() {
        upstreamCalls.set(0);
        entered = new CountDownLatch(0);
        release = new CountDownLatch(0);
    }

    @AfterAll
    static void stop() {
        release.countDown();
        upstream.stop(0);
        upstreamThreads.shutdownNow();
    }

    HttpRequest request(String path) {
        return HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + path))
            .timeout(Duration.ofSeconds(5)).header("Authorization", "Bearer " + TOKEN).GET().build();
    }

    UsernamePasswordAuthenticationToken identity() {
        var client = new GatewaySecurity.Client("analyst", "capacity-test", "synthetic",
            List.of("research:read", "research:run"));
        return new UsernamePasswordAuthenticationToken(client, null, List.of());
    }

    @Test
    void saturatedRealTomcatKeepsHealthResponsiveAndRejectsWithoutReadingOrForwarding() throws Exception {
        entered = new CountDownLatch(6);
        release = new CountDownLatch(1);
        List<CompletableFuture<HttpResponse<String>>> pending = new ArrayList<>();
        try {
            for (int i = 0; i < 6; i++) {
                pending.add(http.sendAsync(request("/api/status"), HttpResponse.BodyHandlers.ofString()));
            }
            assertTrue(entered.await(4, TimeUnit.SECONDS), "Six slow requests must reach the real upstream");
            var refused = http.send(HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/api/runs"))
                .timeout(Duration.ofSeconds(2)).header("Authorization", "Bearer " + TOKEN)
                .header("Content-Type", "application/json").POST(HttpRequest.BodyPublishers.ofString("{}"))
                .build(), HttpResponse.BodyHandlers.ofString());
            assertEquals(503, refused.statusCode());
            assertEquals("gateway_busy", mapper.readTree(refused.body()).get("error").asText());
            assertEquals("2", refused.headers().firstValue("Retry-After").orElseThrow());
            assertEquals(6, upstreamCalls.get(), "Rejected writes must never reach the upstream");
            var unreadBody = new MockHttpServletRequest("POST", "/api/runs") {
                @Override public ServletInputStream getInputStream() {
                    throw new AssertionError("A saturated request must not read its body");
                }
            };
            assertEquals(503, controller.proxy(unreadBody, identity()).getStatusCode().value());
            var health = http.send(HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/health"))
                .timeout(Duration.ofSeconds(2)).GET().build(), HttpResponse.BodyHandlers.ofString());
            assertEquals(200, health.statusCode());
            assertEquals("ok", mapper.readTree(health.body()).get("status").asText());
        } finally {
            release.countDown();
            CompletableFuture.allOf(pending.toArray(CompletableFuture[]::new)).get(5, TimeUnit.SECONDS);
        }
        for (var result : pending) assertEquals(200, result.get().statusCode());
        assertEquals(200, http.send(request("/api/status"), HttpResponse.BodyHandlers.ofString()).statusCode());
        assertEquals(7, upstreamCalls.get(), "Completed calls must release their permits");
    }

    @Test
    void validationRejectionsReleaseAdmission() throws Exception {
        for (int i = 0; i < 7; i++) {
            var invalid = new MockHttpServletRequest("POST", "/api/runs");
            invalid.setContent("x".getBytes(StandardCharsets.UTF_8));
            assertEquals(415, controller.proxy(invalid, identity()).getStatusCode().value());
        }
        assertEquals(200, http.send(request("/api/status"), HttpResponse.BodyHandlers.ofString()).statusCode());
        assertEquals(1, upstreamCalls.get());
    }

    @Test
    void transportFailuresReleaseAdmission() throws Exception {
        int closedPort;
        try (var socket = new ServerSocket(0)) { closedPort = socket.getLocalPort(); }
        var unavailable = new GatewayController(mapper, "http://127.0.0.1:" + closedPort, "", SECRET);
        for (int i = 0; i < 7; i++) {
            var response = unavailable.proxy(new MockHttpServletRequest("GET", "/api/status"), identity());
            assertEquals(503, response.getStatusCode().value());
            assertEquals("python_service_unavailable", mapper.readTree(response.getBody()).get("error").asText());
        }
    }

    @Test
    void interruptedCallsRestoreFlagAndReleaseAdmission() throws Exception {
        var interrupted = new GatewayController(mapper,
            "http://127.0.0.1:" + upstream.getAddress().getPort(), "", SECRET);
        for (int i = 0; i < 7; i++) {
            var result = new AtomicReference<ResponseEntity<byte[]>>();
            var failure = new AtomicReference<Throwable>();
            var flag = new AtomicBoolean();
            var thread = new Thread(() -> {
                Thread.currentThread().interrupt();
                try {
                    result.set(interrupted.proxy(new MockHttpServletRequest("GET", "/api/status"), identity()));
                    flag.set(Thread.currentThread().isInterrupted());
                } catch (Throwable ex) { failure.set(ex); }
            });
            thread.start();
            thread.join(2000);
            assertFalse(thread.isAlive());
            assertNull(failure.get());
            assertTrue(flag.get(), "The caller's interruption must remain observable");
            assertEquals(503, result.get().getStatusCode().value());
            assertEquals("python_request_interrupted",
                mapper.readTree(result.get().getBody()).get("error").asText());
        }
        assertEquals(200, interrupted.proxy(new MockHttpServletRequest("GET", "/api/status"), identity())
            .getStatusCode().value());
    }
}
