package com.campuspulse;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.scheduling.annotation.EnableAsync;

/**
 * @EnableAsync activates Spring's async method execution support so that
 * IntelligenceTrigger.processAsync() runs in a background thread and does not
 * block the HTTP response to the student's report submission.
 */
@SpringBootApplication
@EnableAsync
public class CampusPulseApplication {

    public static void main(String[] args) {
        SpringApplication.run(CampusPulseApplication.class, args);
    }
}
