//go:build evidence

package main

import (
	"encoding/json"
	"log"
	"os"
	"os/signal"
	"runtime"
	"syscall"
	"time"
)

func init() {
	if os.Getenv("CODEOS_RUNTIME_EVIDENCE") != "1" {
		return
	}
	samples := make(chan os.Signal, 1)
	signal.Notify(samples, syscall.SIGUSR1)
	go func() {
		for range samples {
			snapshot, _ := json.Marshal(map[string]any{
				"goroutines": runtime.NumGoroutine(),
				"pid":        os.Getpid(),
				"unix_ns":    time.Now().UnixNano(),
			})
			log.Printf("runtime_evidence %s", snapshot)
		}
	}()
}
