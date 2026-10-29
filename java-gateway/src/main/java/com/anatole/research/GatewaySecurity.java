package com.anatole.research;
import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.core.authority.SimpleGrantedAuthority;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.authentication.UsernamePasswordAuthenticationFilter;
import org.springframework.web.filter.OncePerRequestFilter;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.List;
import java.util.HashSet;

@Configuration
public class GatewaySecurity {
    public record Client(String subject,String tenant,String token_sha256,List<String> permissions) {}
    private final List<Client> clients;
    private final GatewayRateLimit limiter;
    public GatewaySecurity(ObjectMapper mapper,String config) throws IOException { this(mapper,config,240); }
    @Autowired
    public GatewaySecurity(ObjectMapper mapper,@Value("${CLIENTS_JSON:[]}") String config,
                           @Value("${GATEWAY_REQUESTS_PER_MINUTE:240}") int requestsPerMinute) throws IOException {
        try { clients=List.copyOf(mapper.readValue(config,new TypeReference<List<Client>>(){})); }
        catch(Exception ex) { throw new IllegalArgumentException("CLIENTS_JSON must be a valid identity registry"); }
        if(clients.isEmpty()||clients.size()>10000)throw new IllegalArgumentException("CLIENTS_JSON must configure 1..10000 identities");
        var subjects=new HashSet<String>(); var hashes=new HashSet<String>();
        for(Client c:clients){
            if(c==null||c.subject()==null||!c.subject().matches("[A-Za-z0-9_.:@-]{1,128}")
                ||c.tenant()==null||!c.tenant().matches("[A-Za-z0-9_.:@-]{1,128}")
                ||c.token_sha256()==null||!c.token_sha256().matches("[0-9a-f]{64}")
                ||c.permissions()==null||c.permissions().size()>32
                ||!subjects.add(c.subject())||!hashes.add(c.token_sha256())
                ||new HashSet<>(c.permissions()).size()!=c.permissions().size()
                ||c.permissions().stream().anyMatch(p->p==null||!p.matches("[a-z][a-z0-9_-]*:[a-z][a-z0-9_-]*")))
                throw new IllegalArgumentException("Malformed or ambiguous client policy");
        }
        limiter=new GatewayRateLimit(requestsPerMinute);
    }
    public Client authenticate(String token){
        if(token==null||token.length()<32||token.length()>512)return null;
        String hash=sha256(token.getBytes(StandardCharsets.UTF_8));
        for(Client c:clients)if(MessageDigest.isEqual(hash.getBytes(StandardCharsets.US_ASCII),c.token_sha256().getBytes(StandardCharsets.US_ASCII)))return c;
        return null;
    }
    public static String sha256(byte[] input){try{return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(input));}catch(Exception e){throw new IllegalStateException(e);}}
    @Bean SecurityFilterChain filterChain(HttpSecurity http) throws Exception {
        http.csrf(csrf->csrf.disable()).sessionManagement(s->s.sessionCreationPolicy(SessionCreationPolicy.STATELESS))
            .authorizeHttpRequests(a->a.requestMatchers("/health","/","/index.html","/connection.js","/app.js","/styles.css","/examples/financials.json","/examples/docs.json","/examples/financials-template.csv").permitAll().anyRequest().authenticated())
            .headers(h->h.contentSecurityPolicy(c->c.policyDirectives("default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")))
            .exceptionHandling(e->e.authenticationEntryPoint((req,res,ex)->{res.setStatus(401);res.setContentType("application/json");res.getWriter().write("{\"error\":\"unauthorized\"}");}))
            .addFilterBefore(new OncePerRequestFilter(){
                @Override protected void doFilterInternal(HttpServletRequest req,HttpServletResponse res,FilterChain chain) throws ServletException,IOException{
                    String header=req.getHeader("Authorization");
                    Client c=header!=null&&header.startsWith("Bearer ")?authenticate(header.substring(7)):null;
                    if(c!=null){
                        if(req.getRequestURI().startsWith("/api/")){
                            int retryAfter=limiter.acquire(c.tenant(),c.subject());
                            if(retryAfter>0){
                                res.setStatus(429);res.setHeader("Retry-After",Integer.toString(retryAfter));
                                res.setHeader("Cache-Control","no-store");res.setContentType("application/json");
                                res.getWriter().write("{\"error\":\"rate_limit_exceeded\"}");return;
                            }
                        }
                        SecurityContextHolder.getContext().setAuthentication(new UsernamePasswordAuthenticationToken(c,null,c.permissions().stream().map(SimpleGrantedAuthority::new).toList()));
                    }
                    chain.doFilter(req,res);
                }
            },UsernamePasswordAuthenticationFilter.class);
        return http.build();
    }
}
