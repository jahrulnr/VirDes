// Command virdes gives an agent its own VirDes desktop. Without arguments it is
// an MCP server on stdin and stdout.
package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/jahrulnr/virdes/computer-mcp/internal/launcher"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// version is set when a release is built.
var version = "dev"

func main() {
	log.SetFlags(0)
	log.SetPrefix("virdes: ")
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, os.Args[1:]); err != nil {
		log.Fatal(err)
	}
}

func run(ctx context.Context, arguments []string) error {
	config, err := launcher.LoadConfig(strings.TrimPrefix(version, "v"), os.Getenv)
	if err != nil {
		return err
	}
	if len(arguments) == 0 {
		if launcher.IsTerminal(os.Stdin) {
			fmt.Print(launcher.Usage)
			return nil
		}
		server, err := launcher.NewServer(ctx, version, launcher.NewSession(config))
		if err != nil {
			return err
		}
		// The end of stdin is the normal end of a session. The desktop stops by
		// itself, so that a session that continues soon finds it as it was.
		if err := server.Run(ctx, &mcp.StdioTransport{}); err != nil && ctx.Err() == nil {
			return err
		}
		return nil
	}
	if arguments[0] == "version" || arguments[0] == "--version" {
		fmt.Println(version)
		return nil
	}
	return launcher.Command(ctx, config, arguments, os.Stdin, os.Stdout)
}
