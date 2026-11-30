package runner

import (
	"context"
	"errors"
	"io"
	"net"
	"strings"
	"testing"
	"time"
)

type writeEntryConn struct {
	net.Conn
	writeEntered chan struct{}
}

func (c *writeEntryConn) Write(p []byte) (int, error) {
	close(c.writeEntered)
	return c.Conn.Write(p)
}

func TestUnixWorkerCallCancelsBlockedWrite(t *testing.T) {
	const waitLimit = 2 * time.Second
	client, peer := net.Pipe()
	defer client.Close()
	defer peer.Close()
	connection := &writeEntryConn{Conn: client, writeEntered: make(chan struct{})}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	result := make(chan error, 1)
	go func() {
		_, err := callConn(ctx, connection, workerEnvelope{Kind: "ready"})
		result <- err
	}()

	// With no peer read, Write cannot complete until the pipe closes or expires.
	select {
	case <-connection.writeEntered:
	case <-time.After(waitLimit):
		t.Fatal("worker call did not enter Write")
	}
	if err := peer.SetReadDeadline(time.Now().Add(2 * waitLimit)); err != nil {
		t.Fatalf("set peer read deadline: %v", err)
	}
	cancel()

	select {
	case err := <-result:
		if err != context.Canceled {
			t.Fatalf("worker call returned %v, want context.Canceled", err)
		}
	case <-time.After(waitLimit):
		t.Fatalf("worker call remained blocked in Write for %s after cancellation", waitLimit)
	}
	if n, err := peer.Read(make([]byte, 1)); n != 0 || err != io.EOF {
		t.Fatalf("peer read returned (%d, %v), want (0, EOF)", n, err)
	}
}

func TestUnixWorkerCallPreservesNonCancelWriteError(t *testing.T) {
	client, peer := net.Pipe()
	defer client.Close()
	if err := peer.Close(); err != nil {
		t.Fatalf("close peer before sending: %v", err)
	}

	_, err := callConn(context.Background(), client, workerEnvelope{Kind: "ready"})
	if !errors.Is(err, io.ErrClosedPipe) || !strings.HasPrefix(err.Error(), "send worker request: ") {
		t.Fatalf("worker call returned %v, want send worker request wrapping io.ErrClosedPipe", err)
	}
}
