package com.anatole.research;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.core.env.Environment;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.HexFormat;
import java.util.List;
import java.util.concurrent.atomic.AtomicReference;
import static org.junit.jupiter.api.Assertions.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

@SpringBootTest
@AutoConfigureMockMvc
class GatewayHttpTest {
    static final String TOKEN="test-only-http-token-with-more-than-32-characters";
    static final String SECRET="test-only-service-secret-with-more-than-32-characters";
    record Forwarded(String path,String method,String identity,String signature,String body,String authorization,
                     String protocol,String upgrade,String http2Settings,String connection){}
    static final AtomicReference<Forwarded> received=new AtomicReference<>();
    static final HttpServer upstream;
    static {
        try {
            upstream=HttpServer.create(new InetSocketAddress("127.0.0.1",0),0);
            upstream.createContext("/v1",exchange->{
                received.set(new Forwarded(exchange.getRequestURI().getPath(),exchange.getRequestMethod(),
                    exchange.getRequestHeaders().getFirst("X-Gateway-Identity"),exchange.getRequestHeaders().getFirst("X-Gateway-Signature"),
                    new String(exchange.getRequestBody().readAllBytes(),StandardCharsets.UTF_8),exchange.getRequestHeaders().getFirst("Authorization"),
                    exchange.getProtocol(),exchange.getRequestHeaders().getFirst("Upgrade"),
                    exchange.getRequestHeaders().getFirst("HTTP2-Settings"),exchange.getRequestHeaders().getFirst("Connection")));
                byte[] response="{\"ok\":true}".getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(200,response.length);exchange.getResponseBody().write(response);exchange.close();
            });upstream.start();
        } catch(Exception e){throw new ExceptionInInitializerError(e);}
    }
    @DynamicPropertySource static void properties(DynamicPropertyRegistry registry){
        registry.add("CLIENTS_JSON",()->"[{\"subject\":\"analyst\",\"tenant\":\"test-team\",\"token_sha256\":\""+GatewaySecurity.sha256(TOKEN.getBytes(StandardCharsets.UTF_8))+"\",\"permissions\":[\"research:read\",\"research:run\"]}]");
        registry.add("SERVICE_SECRET",()->SECRET);registry.add("PYTHON_URL",()->"http://127.0.0.1:"+upstream.getAddress().getPort());
        registry.add("PYTHON_HOSTPORT",()->"invalid discovery value ignored because PYTHON_URL is explicit");
        registry.add("PORT",()->"10000");
    }
    @Autowired MockMvc mvc;
    @Autowired ObjectMapper mapper;
    @Autowired Environment environment;
    @BeforeEach void reset(){received.set(null);}
    @AfterAll static void stop(){upstream.stop(0);}

    @Test void renderPortEnvironmentIsUsedBySpringConfiguration(){
        assertEquals(10000,environment.getProperty("server.port",Integer.class));
    }
    @Test void discoveredHostPortActuallyForwardsToPython() throws Exception {
        var controller=new GatewayController(mapper,"","127.0.0.1:"+upstream.getAddress().getPort(),SECRET);
        var request=new MockHttpServletRequest("GET","/api/runs");
        var client=new GatewaySecurity.Client("analyst","test-team","unused-test-hash",List.of("research:read"));
        var result=controller.proxy(request,new UsernamePasswordAuthenticationToken(client,null,List.of()));
        assertEquals(200,result.getStatusCode().value());
        assertEquals("/v1/runs",received.get().path());
        assertNotNull(received.get().signature());
    }
    @Test void realUpstreamReceivesHttp11WithoutUpgradeNegotiation() throws Exception {
        mvc.perform(get("/api/runs").header("Authorization","Bearer "+TOKEN))
            .andExpect(status().isOk()).andExpect(content().json("{\"ok\":true}"));
        Forwarded actual=received.get();
        assertEquals("HTTP/1.1",actual.protocol());
        assertNull(actual.upgrade());
        assertNull(actual.http2Settings());
        assertTrue(actual.connection()==null||!actual.connection().toLowerCase(java.util.Locale.ROOT).contains("upgrade"));
    }

    @Test void shellIsPublicButDataRequiresAuthentication() throws Exception {
        mvc.perform(get("/")).andExpect(status().isOk()).andExpect(header().exists("Content-Security-Policy"));
        mvc.perform(get("/api/runs")).andExpect(status().isUnauthorized());
        assertNull(received.get());
    }
    @Test void disallowedToolsAndInsufficientPermissionsNeverReachPython() throws Exception {
        mvc.perform(post("/api/tools/shell").header("Authorization","Bearer "+TOKEN)).andExpect(status().isNotFound());
        mvc.perform(post("/api/runs/00000000-0000-0000-0000-000000000000/review").header("Authorization","Bearer "+TOKEN).contentType("application/json").content("{}"))
            .andExpect(status().isForbidden());
        assertNull(received.get());
    }
    @Test void callerCannotForgeDownstreamIdentityAndSignatureBindsBody() throws Exception {
        String body="{\"question\":\"cash flow\"}";
        mvc.perform(post("/api/runs").header("Authorization","Bearer "+TOKEN).header("X-Gateway-Identity","attacker")
            .header("X-Gateway-Signature","forged").contentType("application/json").content(body)).andExpect(status().isOk());
        Forwarded f=received.get();assertEquals("/v1/runs",f.path());assertNull(f.authorization());assertEquals(body,f.body());
        var identity=mapper.readTree(Base64.getUrlDecoder().decode(f.identity()));
        assertEquals("test-team",identity.get("tenant").asText());assertEquals("analyst",identity.get("sub").asText());
        assertTrue(identity.get("exp").asLong()-identity.get("iat").asLong()<=60);
        String signed=String.join("\n",f.identity(),f.method(),f.path(),GatewaySecurity.sha256(body.getBytes(StandardCharsets.UTF_8)));
        Mac mac=Mac.getInstance("HmacSHA256");mac.init(new SecretKeySpec(SECRET.getBytes(StandardCharsets.UTF_8),"HmacSHA256"));
        assertEquals(HexFormat.of().formatHex(mac.doFinal(signed.getBytes(StandardCharsets.UTF_8))),f.signature());
    }
    @Test void unknownQueryAndOversizeBodyAreRejectedBeforeForwarding() throws Exception {
        mvc.perform(get("/api/runs?tenant=another-team").header("Authorization","Bearer "+TOKEN)).andExpect(status().isNotFound());
        mvc.perform(post("/api/runs").header("Authorization","Bearer "+TOKEN).contentType("application/json").content("x".repeat(1_500_001))).andExpect(status().isPayloadTooLarge());
        assertNull(received.get());
    }
}
