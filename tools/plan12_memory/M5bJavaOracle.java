import com.sun.source.tree.BreakTree;
import com.sun.source.tree.ClassTree;
import com.sun.source.tree.CompilationUnitTree;
import com.sun.source.tree.ContinueTree;
import com.sun.source.tree.IdentifierTree;
import com.sun.source.tree.ImportTree;
import com.sun.source.tree.LabeledStatementTree;
import com.sun.source.tree.MemberReferenceTree;
import com.sun.source.tree.MemberSelectTree;
import com.sun.source.tree.MethodTree;
import com.sun.source.tree.PackageTree;
import com.sun.source.tree.Tree;
import com.sun.source.tree.TypeParameterTree;
import com.sun.source.tree.VariableTree;
import com.sun.source.util.JavacTask;
import com.sun.source.util.SourcePositions;
import com.sun.source.util.TreePath;
import com.sun.source.util.TreePathScanner;
import com.sun.source.util.Trees;
import com.sun.tools.javac.tree.JCTree;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import javax.lang.model.element.Element;
import javax.lang.model.element.ElementKind;
import javax.lang.model.element.PackageElement;
import javax.lang.model.element.TypeElement;
import javax.lang.model.type.TypeKind;
import javax.lang.model.util.Elements;
import javax.tools.DiagnosticCollector;
import javax.tools.JavaCompiler;
import javax.tools.JavaFileObject;
import javax.tools.StandardJavaFileManager;
import javax.tools.ToolProvider;

/**
 * Plan 12.21 probe: what javac binds each Java name to. Arguments: corpus root, a file listing its sources, an empty folder, the output.
 *
 * Sources are parsed and analysed, never generated or run: no annotation processing, and class path and source path are the empty folder.
 * Output rows, tab-separated, offsets in UTF-16 units: `D path offset name kind owner` for a declaration, `U path offset name form target...`
 * for a name javac settled (`path::Owner.name`, or `other:<what>`), `E count` for errors. A name with no row was not settled.
 */
public class M5bJavaOracle {
    static Trees trees;
    static Elements elements;
    static SourcePositions positions;
    static final Map<Element, String> declared = new HashMap<>();
    static final List<String> rows = new ArrayList<>();

    public static void main(String[] args) throws Exception {
        Path root = Path.of(args[0]).toRealPath();
        List<Path> files = new ArrayList<>();
        for (String line : Files.readAllLines(Path.of(args[1]), StandardCharsets.UTF_8)) files.add(root.resolve(line));
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        DiagnosticCollector<JavaFileObject> problems = new DiagnosticCollector<>();
        StandardJavaFileManager manager = compiler.getStandardFileManager(problems, null, StandardCharsets.UTF_8);
        List<String> options =
                List.of("-proc:none", "-implicit:none", "-classpath", args[2], "-sourcepath", args[2], "-d", args[2], "-Xmaxerrs", "0", "-nowarn");
        JavacTask task = (JavacTask) compiler.getTask(null, manager, problems, options, null, manager.getJavaFileObjectsFromPaths(files));
        trees = Trees.instance(task);
        elements = task.getElements();
        positions = trees.getSourcePositions();
        List<CompilationUnitTree> units = new ArrayList<>();
        for (CompilationUnitTree unit : task.parse()) units.add(unit);
        task.analyze();
        for (boolean declaring : new boolean[] {true, false}) {
            for (CompilationUnitTree unit : units) {
                String path = root.relativize(Path.of(unit.getSourceFile().toUri())).toString().replace('\\', '/');
                String text = unit.getSourceFile().getCharContent(true).toString();
                TreePathScanner<Void, Void> scan = declaring ? new Declarations(path, text, unit) : new Uses(path, text, unit);
                scan.scan(new TreePath(unit), null);
            }
        }
        long errors = problems.getDiagnostics().stream().filter(item -> item.getKind() == javax.tools.Diagnostic.Kind.ERROR).count();
        rows.add("E\t" + errors);
        try (PrintWriter out = new PrintWriter(Files.newBufferedWriter(Path.of(args[3]), StandardCharsets.UTF_8))) {
            for (String row : rows) out.print(row + "\n");
        }
    }

    /** Whether the source has exactly this name at a place; compiler-made members and enum constants' hidden types do not. */
    static boolean written(String text, int at, String name) {
        if (at < 0 || name.isEmpty() || !text.startsWith(name, at)) return false;
        int end = at + name.length();
        return (at == 0 || !Character.isJavaIdentifierPart(text.charAt(at - 1)))
                && (end >= text.length() || !Character.isJavaIdentifierPart(text.charAt(end)));
    }

    static int find(String text, int from, String name) {
        for (int at = text.indexOf(name, Math.max(from, 0)); at >= 0; at = text.indexOf(name, at + 1)) if (written(text, at, name)) return at;
        return -1;
    }

    /** `Outer.Inner` when every enclosing element up to the package is a type; null for local and anonymous types. */
    static String owner(Element type) {
        String name = "";
        for (Element at = type; !(at instanceof PackageElement); at = at.getEnclosingElement()) {
            if (at == null || !(at.getKind().isClass() || at.getKind().isInterface()) || at.getSimpleName().isEmpty()) return null;
            name = name.isEmpty() ? at.getSimpleName().toString() : at.getSimpleName() + "." + name;
        }
        return name;
    }

    static class Declarations extends TreePathScanner<Void, Void> {
        final String path;
        final String text;
        final CompilationUnitTree unit;

        Declarations(String path, String text, CompilationUnitTree unit) {
            this.path = path;
            this.text = text;
            this.unit = unit;
        }

        void declare(Element element, String name, int at, String kind) {
            if (element == null || !written(text, at, name)) return;
            Element around = element.getEnclosingElement();
            String owner = around instanceof PackageElement ? "" : around == null ? null : owner(around);
            if (owner == null) {
                rows.add(String.join("\t", "U", path, "" + at, name, "definition", "other:local definition"));
                declared.put(element, "other:local definition " + path + ":" + at);
                return;
            }
            declared.put(element, path + "::" + (owner.isEmpty() ? "" : owner + ".") + name);
            rows.add(String.join("\t", "D", path, "" + at, name, kind, owner));
        }

        @Override
        public Void visitClass(ClassTree node, Void none) {
            String name = node.getSimpleName().toString();
            if (!name.isEmpty()) {
                int from = (int) positions.getEndPosition(unit, node.getModifiers());
                int start = (int) positions.getStartPosition(unit, node);
                declare(trees.getElement(getCurrentPath()), name, find(text, Math.max(from, start), name), "class");
            }
            return super.visitClass(node, none);
        }

        @Override
        public Void visitMethod(MethodTree node, Void none) {
            Element element = trees.getElement(getCurrentPath());
            if (element != null && element.getKind() == ElementKind.METHOD)
                declare(element, node.getName().toString(), ((JCTree) node).pos, "method");
            else if (element != null) {
                String type = element.getEnclosingElement().getSimpleName().toString();
                if (written(text, ((JCTree) node).pos, type))
                    rows.add(String.join("\t", "D", path, "" + ((JCTree) node).pos, type, "constructor", "" + owner(element.getEnclosingElement())));
            }
            return super.visitMethod(node, none);
        }
    }

    static class Uses extends TreePathScanner<Void, Void> {
        final String path;
        final String text;
        final CompilationUnitTree unit;
        boolean importing;

        Uses(String path, String text, CompilationUnitTree unit) {
            this.path = path;
            this.text = text;
            this.unit = unit;
        }

        void use(String name, int at, String form, Set<String> targets) {
            if (written(text, at, name) && !targets.isEmpty())
                rows.add(String.join("\t", "U", path, "" + at, name, form) + "\t" + String.join("\t", targets));
        }

        void other(String name, int at, String what) {
            use(name, at, "declaration", Set.of("other:" + what));
        }

        static Set<String> target(Element element) {
            if (element == null || element.asType() != null && element.asType().getKind() == TypeKind.ERROR) return Set.of();
            String identity = declared.get(element);
            return Set.of(identity != null ? identity : ("other:" + element.getKind() + " " + element.getEnclosingElement() + "." + element));
        }

        /** How a name is reached: `type`, `own-class`, `static` (through a type or a static import) or `receiver`. */
        String form(Element found, Tree through) {
            if (importing) return "import";
            if (found != null && (found.getKind().isClass() || found.getKind().isInterface())) return "type";
            if (through == null) {
                if (found == null || !(found.getEnclosingElement() instanceof TypeElement)) return "static";
                for (TreePath at = getCurrentPath(); at != null; at = at.getParentPath())
                    if (at.getLeaf() instanceof ClassTree && trees.getElement(at) instanceof TypeElement type && elements.getAllMembers(type).contains(found))
                        return "own-class";
                return "static";
            }
            String last = through instanceof MemberSelectTree select ? select.getIdentifier().toString() : through.toString();
            if (last.equals("this") || last.equals("super")) return "own-class";
            Element owner = trees.getElement(new TreePath(getCurrentPath(), through));
            return owner instanceof TypeElement || owner instanceof PackageElement ? "static" : "receiver";
        }

        int end(Tree node) {
            return (int) positions.getEndPosition(unit, node);
        }

        @Override
        public Void visitPackage(PackageTree node, Void none) {
            for (Tree at = node.getPackageName(); at != null; at = at instanceof MemberSelectTree select ? select.getExpression() : null) {
                String name = at instanceof MemberSelectTree select ? select.getIdentifier().toString() : at.toString();
                other(name, end(at) - name.length(), "package");
            }
            return scan(node.getAnnotations(), none);
        }

        @Override
        public Void visitImport(ImportTree node, Void none) {
            importing = true;
            MemberSelectTree named = (MemberSelectTree) node.getQualifiedIdentifier();
            if (node.isStatic() && !named.getIdentifier().contentEquals("*")) {
                Element type = trees.getElement(new TreePath(new TreePath(getCurrentPath(), named), named.getExpression()));
                Set<String> found = new TreeSet<>();
                if (type instanceof TypeElement owner)
                    for (Element member : elements.getAllMembers(owner))
                        if (member.getSimpleName().equals(named.getIdentifier())) found.addAll(target(member));
                String name = named.getIdentifier().toString();
                use(name, end(named) - name.length(), "import", found);
                qualifier(new TreePath(getCurrentPath(), named), named.getExpression());
            } else super.visitImport(node, none);
            importing = false;
            return null;
        }

        void qualifier(TreePath parent, Tree child) {
            new Uses(path, text, unit) {
                {
                    importing = true;
                }
            }.scan(new TreePath(parent, child), null);
        }

        @Override
        public Void visitIdentifier(IdentifierTree node, Void none) {
            Element found = trees.getElement(getCurrentPath());
            use(node.getName().toString(), (int) positions.getStartPosition(unit, node), form(found, null), target(found));
            return null;
        }

        @Override
        public Void visitMemberSelect(MemberSelectTree node, Void none) {
            String name = node.getIdentifier().toString();
            Element found = trees.getElement(getCurrentPath());
            use(name, end(node) - name.length(), form(found, node.getExpression()), target(found));
            return super.visitMemberSelect(node, none);
        }

        @Override
        public Void visitMemberReference(MemberReferenceTree node, Void none) {
            String name = node.getName().toString();
            Element found = trees.getElement(getCurrentPath());
            use(name, end(node) - name.length(), form(found, node.getQualifierExpression()), target(found));
            return super.visitMemberReference(node, none);
        }

        @Override
        public Void visitVariable(VariableTree node, Void none) {
            other(node.getName().toString(), ((JCTree) node).pos, "variable");
            return super.visitVariable(node, none);
        }

        @Override
        public Void visitTypeParameter(TypeParameterTree node, Void none) {
            other(node.getName().toString(), ((JCTree) node).pos, "type parameter");
            return super.visitTypeParameter(node, none);
        }

        void label(CharSequence name, Tree node) {
            if (name != null) other(name.toString(), find(text, (int) positions.getStartPosition(unit, node), name.toString()), "label");
        }

        @Override
        public Void visitLabeledStatement(LabeledStatementTree node, Void none) {
            label(node.getLabel(), node);
            return super.visitLabeledStatement(node, none);
        }

        @Override
        public Void visitBreak(BreakTree node, Void none) {
            label(node.getLabel(), node);
            return null;
        }

        @Override
        public Void visitContinue(ContinueTree node, Void none) {
            label(node.getLabel(), node);
            return null;
        }
    }
}
