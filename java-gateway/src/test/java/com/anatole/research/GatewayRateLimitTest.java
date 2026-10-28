package com.anatole.research;

import org.junit.jupiter.api.Test;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import static org.junit.jupiter.api.Assertions.*;

class GatewayRateLimitTest {
    @Test void independentIdentitiesAndRefill() {
        var clock = new AtomicLong(0);
        var limiter = new GatewayRateLimit(30,clock::get);
        for(int i=0;i<30;i++)assertEquals(0,limiter.acquire("team","alice"));
        assertEquals(2,limiter.acquire("team","alice"));
        assertEquals(0,limiter.acquire("team","bob"));
        assertEquals(0,limiter.acquire("other-team","alice"));
        clock.addAndGet(2_000_000_000L);
        assertEquals(0,limiter.acquire("team","alice"));
        assertEquals(2,limiter.acquire("team","alice"));
    }
    @Test void concurrentBurstCannotOverspend() throws Exception {
        var limiter = new GatewayRateLimit(30,()->0L);
        var admitted = new AtomicInteger();
        try(var executor=Executors.newFixedThreadPool(16)) {
            var jobs=new java.util.ArrayList<java.util.concurrent.Future<?>>();
            for(int i=0;i<100;i++)jobs.add(executor.submit(()->{if(limiter.acquire("team","alice")==0)admitted.incrementAndGet();}));
            for(var job:jobs)job.get();
        }
        assertEquals(30,admitted.get());
    }
}
