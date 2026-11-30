// evidence-client cancels a real HTTP execution upon receiving a signal on stdin.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

func run() error {
	if len(os.Args) != 2 {
		return fmt.Errorf("usage: evidence-client <JSON request>")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://127.0.0.1:8003/internal/judge/runs", strings.NewReader(os.Args[1]))
	if err != nil {
		return err
	}
	request.Header.Set("Authorization", "Bearer "+os.Getenv("CODELAB_JUDGE_TOKEN"))
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("Idempotency-Key", fmt.Sprintf("cancel-%d", time.Now().UnixNano()))
	transport := &http.Transport{DisableKeepAlives: true}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport}
	requestDone := make(chan error, 1)
	go func() {
		reply, err := client.Do(request)
		if err == nil {
			defer reply.Body.Close()
			_, _ = io.Copy(io.Discard, reply.Body)
			err = fmt.Errorf("unexpected response before cancellation: %d", reply.StatusCode)
		}
		requestDone <- err
	}()
	input := make(chan error, 1)
	go func() {
		_, err := bufio.NewReader(os.Stdin).ReadString('\n')
		input <- err
	}()
	select {
	case err := <-requestDone:
		return err
	case err := <-input:
		if err != nil {
			return err
		}
	}
	start := time.Now()
	cancel()
	err = <-requestDone
	receipt := map[string]any{
		"cancel_unix_ns":   start.UnixNano(),
		"cancel_return_ms": float64(time.Since(start)) / float64(time.Millisecond),
		"context_canceled": errors.Is(err, context.Canceled),
	}
	if err != nil {
		receipt["error"] = err.Error()
	}
	if encodeErr := json.NewEncoder(os.Stdout).Encode(receipt); encodeErr != nil {
		return encodeErr
	}
	if !errors.Is(err, context.Canceled) {
		return fmt.Errorf("cancelled request unexpectedly returned %v", err)
	}
	return nil
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
