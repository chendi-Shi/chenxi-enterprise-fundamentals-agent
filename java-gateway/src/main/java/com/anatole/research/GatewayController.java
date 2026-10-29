package com.anatole.research;
import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.servlet.http.HttpServletRequest;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.ResponseEntity;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.*;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.net.URI;
import java.net.ConnectException;
import java.net.NoRouteToHostException;
import java.net.UnknownHostException;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.*;
import java.util.concurrent.Semaphore;

@RestController
public class GatewayController {
    private static final Logger log=LoggerFactory.getLogger(GatewayController.class);
    private final ObjectMapper mapper;private final String base;private final String secret;
    // The free profile has eight servlet threads. Never wait for admission:
    // reserve capacity for health checks and immediate overload responses.
    private final Semaphore proxySlots=new Semaphore(6);
    private final HttpClient http=HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1)
        .connectTimeout(Duration.ofSeconds(5)).followRedirects(HttpClient.Redirect.NEVER).build();
    public GatewayController(ObjectMapper mapper,@Value("${PYTHON_URL:}") String explicitUrl,
                             @Value("${PYTHON_HOSTPORT:}") String hostPort,@Value("${SERVICE_SECRET:}") String secret){
        this.mapper=mapper;this.base=resolvePythonUrl(explicitUrl,hostPort);this.secret=secret;
        if(secret.length()<32)throw new IllegalArgumentException("SERVICE_SECRET must have at least 32 characters");
    }
    static String resolvePythonUrl(String explicitUrl,String hostPort){
        boolean explicit=explicitUrl!=null&&!explicitUrl.isBlank();
        boolean discovered=!explicit&&hostPort!=null&&!hostPort.isBlank();
        String candidate=explicit?explicitUrl:discovered?"http://"+hostPort:"http://python-api:8000";
        try{
            URI uri=URI.create(candidate);
            if(!List.of("http","https").contains(uri.getScheme())||uri.getHost()==null||uri.getHost().isBlank()
                ||uri.getUserInfo()!=null||uri.getQuery()!=null||uri.getFragment()!=null
                ||uri.getPort()==0||uri.getPort()>65535
                ||(discovered&&!hostPort.equals(uri.getRawAuthority())))throw new IllegalArgumentException();
            return candidate.replaceAll("/+$","");
        }catch(IllegalArgumentException ex){
            // Configuration may accidentally contain credentials; never echo it.
            throw new IllegalArgumentException("Invalid Python service URL configuration");
        }
    }
    @GetMapping("/health") public Map<String,String> health(){return Map.of("status","ok","component","java-gateway");}
    @RequestMapping("/api/**") public ResponseEntity<byte[]> proxy(HttpServletRequest request,Authentication auth) throws Exception {
        String path=request.getRequestURI(),permission=RoutePolicy.permission(request.getMethod(),path);
        if(permission==null||request.getQueryString()!=null)return error(404,"unknown_route");
        GatewaySecurity.Client client=(GatewaySecurity.Client)auth.getPrincipal();
        if(!client.permissions().contains(permission))return error(403,"permission_denied");
        if(!proxySlots.tryAcquire())return ResponseEntity.status(503)
            .header("Content-Type","application/json").header("Cache-Control","no-store")
            .header("Retry-After","2").body(mapper.writeValueAsBytes(Map.of("error","gateway_busy")));
        long startedNanos=System.nanoTime();
        try{
            if(request.getContentLengthLong()>1_500_000)return error(413,"body_too_large");
            byte[] body=request.getInputStream().readNBytes(1_500_001);if(body.length>1_500_000)return error(413,"body_too_large");
            if(body.length>0&&(request.getContentType()==null||!request.getContentType().startsWith("application/json")))return error(415,"json_required");
            String downstream="/v1"+path.substring(4);long now=Instant.now().getEpochSecond();
            Map<String,Object> claims=new LinkedHashMap<>();claims.put("sub",client.subject());claims.put("tenant",client.tenant());claims.put("permissions",client.permissions());claims.put("iat",now);claims.put("exp",now+45);claims.put("nonce",UUID.randomUUID().toString());
            String encoded=Base64.getUrlEncoder().withoutPadding().encodeToString(mapper.writeValueAsBytes(claims));
            String payload=String.join("\n",encoded,request.getMethod(),downstream,GatewaySecurity.sha256(body));
            Mac mac=Mac.getInstance("HmacSHA256");mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8),"HmacSHA256"));
            String signature=HexFormat.of().formatHex(mac.doFinal(payload.getBytes(StandardCharsets.UTF_8)));
            HttpRequest.Builder builder=HttpRequest.newBuilder(URI.create(base+downstream)).timeout(Duration.ofSeconds(20))
                .header("Content-Type","application/json").header("X-Gateway-Identity",encoded).header("X-Gateway-Signature",signature)
                .method(request.getMethod(),HttpRequest.BodyPublishers.ofByteArray(body));
            String idempotency=request.getHeader("Idempotency-Key");if(idempotency!=null){if(!idempotency.matches("[A-Za-z0-9_.:@-]{1,128}"))return error(400,"invalid_idempotency_key");builder.header("Idempotency-Key",idempotency);}
            HttpResponse<byte[]> response=http.send(builder.build(),HttpResponse.BodyHandlers.ofByteArray());
            return ResponseEntity.status(response.statusCode()).header("Content-Type","application/json").header("Cache-Control","no-store").body(response.body());
        }catch(java.io.IOException ex){
            recordProxyFailure(ex,startedNanos);
            return error(503,"python_service_unavailable");
        }
        catch(InterruptedException ex){
            recordProxyFailure(ex,startedNanos);
            Thread.currentThread().interrupt();
            return error(503,"python_request_interrupted");
        }finally{proxySlots.release();}
    }
    static void recordProxyFailure(Exception failure,long startedNanos){
        String category=failure instanceof HttpTimeoutException?"http_timeout"
            :failure instanceof ConnectException||failure instanceof UnknownHostException
                ||failure instanceof NoRouteToHostException?"connection_failure"
            :failure instanceof InterruptedException?"interrupted":"io_failure";
        // Proxy elapsed time includes request preparation. Never log exception
        // messages/causes, a Throwable, URIs, claims, credentials, or bodies.
        long elapsedMillis=Math.max(0,(System.nanoTime()-startedNanos)/1_000_000);
        log.warn("gateway_proxy_failure category={} exception_class={} elapsed_ms={}",
            category,failure.getClass().getSimpleName(),elapsedMillis);
    }
    private ResponseEntity<byte[]> error(int status,String code)throws Exception{return ResponseEntity.status(status).header("Content-Type","application/json").header("Cache-Control","no-store").body(mapper.writeValueAsBytes(Map.of("error",code)));}
}
