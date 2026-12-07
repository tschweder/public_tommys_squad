const express = require("express");

const app = express();
const MARKER = "MARKER_express_body";

app.get("/users", (req, res) => {
  res.json([]);
});

app.post("/users", (req, res) => {
  res.status(201).end();
});

module.exports = app;
