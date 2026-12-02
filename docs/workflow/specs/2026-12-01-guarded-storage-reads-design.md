# Guarded VIOS storage reads

[Issue #2051](https://github.com/randomparity/hmcpctl/issues/2051) covers the read side
of volume-group membership changes. The integration and write-side proof belong to
[#2052](https://github.com/randomparity/hmcpctl/issues/2052).

## Resource documents

The guarded reader receives bounded HTTP response bytes from the existing client.
The XML parser interprets the byte order and XML encoding. A successful read returns
the original resource element alongside its inventory projection. The element preserves
retained children for serialization. The projection supports identity comparisons.
Final group preparation applies the same validation to the independent detail GET and
binds its resource UUID to the requested group.

Use the parked storage reader's checks on resource namespaces, detail cardinality,
complete collections, scoped links and scalar leaves. Reuse the existing Atom entry
projection and complete-feed validation. Invalid documents and unsupported encodings
produce an HMC error before a caller can obtain a resource for submission.

## Disk identity

Read physical and virtual disk IDs from validated scalar leaves. Permitted metadata
can accompany the text. Compare disk names and IDs across independent inventory reads.
A changed ID under a retained physical disk name fails verification.
A rootvg link can identify an unlisted virtual disk only if no listed disk in the
observed groups claims its name or advertised device ID.

## Failure model and verification

Exercise the captured HMC resource shape offline. Vary document encoding, schema
metadata, leaf cardinality and namespace independently. Serialize the returned resource
to check retained non-ASCII content. Use independent HTTP reads for physical identity
and test matching and conflicting rootvg evidence against a listed annotated disk.
Hardware and product mutation entry points belong to the dependent work.
