package main

import (
	"net/http"
)

func main() {
	http.HandleFunc("/ping", ping)
}

func ping(w http.ResponseWriter, r *http.Request) {
	marker := "MARKER_go_body"
	_ = marker
}
