package runner

import (
	"strings"
	"testing"
	"unicode/utf8"
)

func TestExecutionOutputSharesOneByteBudget(t *testing.T) {
	output := &executionOutput{remaining: maxOutputBytes, overflow: make(chan struct{})}
	stdout := make(chan []byte, 1)
	stderr := make(chan []byte, 1)
	go func() { stdout <- output.read(strings.NewReader(strings.Repeat("a", 40*1024))) }()
	go func() { stderr <- output.read(strings.NewReader(strings.Repeat("b", 40*1024))) }()

	gotStdout, gotStderr := <-stdout, <-stderr
	if got := len(gotStdout) + len(gotStderr); got != maxOutputBytes {
		t.Fatalf("retained %d bytes; want %d", got, maxOutputBytes)
	}
	if strings.Trim(string(gotStdout), "a") != "" || strings.Trim(string(gotStderr), "b") != "" {
		t.Fatal("output crossed stream boundaries")
	}
	select {
	case <-output.overflow:
	default:
		t.Fatal("combined overflow did not notify the process supervisor")
	}
}

func TestExecutionOutputExactLimitAndIncompleteUTF8(t *testing.T) {
	output := &executionOutput{remaining: 3, overflow: make(chan struct{})}
	atLimit := output.read(strings.NewReader("中文"[:3]))
	if string(atLimit) != "中" || output.limited {
		t.Fatalf("exact boundary rejected: %q", atLimit)
	}

	output = &executionOutput{remaining: 3, overflow: make(chan struct{})}
	truncated := output.read(strings.NewReader("é文"))
	if got := removeIncompleteUTF8Tail(truncated); string(got) != "é" || !utf8.Valid(got) || !output.limited {
		t.Fatalf("overflow prefix is invalid: %q", got)
	}
}
